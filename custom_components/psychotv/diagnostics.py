"""Diagnostics of the Psycho TV integration.

Everything here is chosen, nothing is copied: no keys, webhook id, addresses, names or
titles, because people attach this to public issues.
"""

from typing import Any

from homeassistant.core import HomeAssistant, split_entity_id

from .const import CONF_KEY_HA, CONF_MEDIA_PLAYER, ICON_AUTO
from .coordinator import PsychoTvConfigEntry
from .panel import can_press, device_kind, is_available


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PsychoTvConfigEntry
) -> dict[str, Any]:
    """Return the diagnostics of a TV."""
    result: dict[str, Any] = {
        "paired": CONF_KEY_HA in entry.data,
        "media_player_chosen": bool(entry.options.get(CONF_MEDIA_PLAYER)),
    }
    # Diagnostics also work for a TV that is not set up.
    if (runtime := getattr(entry, "runtime_data", None)) is None:
        return result

    data = runtime.coordinator.data
    playing = data.playing
    devices = []
    for device in runtime.panel.devices.values():
        state = hass.states.get(device.entity_id)
        devices.append(
            {
                "available": is_available(state),
                "buttons": [
                    {
                        "available": can_press(hass.states.get(button.entity_id)),
                        "confirm": button.confirm,
                        "domain": split_entity_id(button.entity_id)[0],
                    }
                    for button in device.buttons
                ],
                "domain": split_entity_id(device.entity_id)[0],
                "icon": device.icon,
                "icon_chosen": device.icon != ICON_AUTO,
                "kind": device_kind(device.entity_id, state),
                "own_name": bool(device.name),
            }
        )
    return {
        **result,
        "chips": len(runtime.store.chips),
        "devices": devices,
        "sleep_timer": {
            "minutes": runtime.sleep_timer.minutes,
            "running": runtime.sleep_timer.ends_at is not None,
        },
        "tv": {
            "app_version": data.app_version,
            "online": data.online,
            "overlay": data.overlay,
            "playing": {
                "can_next": playing.can_next,
                "can_previous": playing.can_previous,
                "can_seek": playing.can_seek,
                "has_image": bool(playing.image),
                "has_position": playing.position is not None,
                "has_title": bool(playing.title),
                "image_on_tv": playing.image.startswith("local:"),
                "state": playing.state,
            },
            "screen_on": data.screen_on,
            "speak": data.speak,
        },
    }

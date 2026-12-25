"""Constants for the Psycho TV integration."""

from datetime import timedelta
from typing import Final

DOMAIN: Final = "psychotv"

# The port is part of the protocol, not a setting.
PORT: Final = 8765
PROTOCOL_VERSION: Final = 1

# Config entry data. CONF_HOST and CONF_WEBHOOK_ID come from Home Assistant.
CONF_CODE: Final = "code"
CONF_HA_NAME: Final = "ha_name"
CONF_HA_URL: Final = "ha_url"
CONF_KEY_HA: Final = "key_ha"
CONF_KEY_TV: Final = "key_tv"

# Config entry options.
CONF_BUTTONS: Final = "buttons"
CONF_CONFIRM: Final = "confirm"
CONF_DEVICES: Final = "devices"
CONF_MEDIA_PLAYER: Final = "media_player"

EVENT_ACTION: Final = "psychotv_action"

# Limits of the protocol.
MAX_CARD_BUTTONS: Final = 2
MAX_CHIPS: Final = 4
MAX_CHIP_TEXT: Final = 40
MAX_CODE_LENGTH: Final = 7
MAX_DEVICES: Final = 12
MAX_ID: Final = 32
MAX_ITEM_BUTTON_LABEL: Final = 16
MAX_ITEM_BUTTONS: Final = 2
MAX_ITEM_NAME: Final = 40
MAX_ITEM_TEXT: Final = 80
MAX_LABEL: Final = 24
MAX_MESSAGE: Final = 500
MAX_PICTURE_BYTES: Final = 8 * 1024 * 1024
MAX_SLEEP_MINUTES: Final = 240
MAX_TITLE: Final = 120

DEVICE_DOMAINS: Final = [
    "binary_sensor",
    "climate",
    "cover",
    "fan",
    "input_boolean",
    "light",
    "sensor",
    "switch",
]
ICON_AUTO: Final = "auto"
ICONS: Final = [
    "climate",
    "switch",
    "light",
    "cover",
    "info",
    "lamp",
    "pc",
    "tv",
    "fan",
    "plug",
    "door",
    "boiler",
    "thermometer",
]
# What a button of a device can run, and the action that runs it.
PRESS_SERVICES: Final = {
    "button": "press",
    "input_button": "press",
    "scene": "turn_on",
    "script": "turn_on",
}
LEVELS: Final = ["ok", "warn", "alert"]

# The panel and the chips are sent again this often, also when nothing changed.
REPEAT_INTERVAL: Final = timedelta(minutes=10)

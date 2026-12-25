"""The Psycho TV integration."""

from homeassistant.const import (
    CONF_HOST,
    EVENT_CORE_CONFIG_UPDATE,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .client import HELLO_TIMEOUT, PsychoTvError, async_get_client
from .commands import CommandRunner
from .const import CONF_KEY_HA, CONF_KEY_TV, CONF_MEDIA_PLAYER, DOMAIN
from .coordinator import PsychoTvConfigEntry, PsychoTvCoordinator, PsychoTvRuntime
from .panel import HomePanel
from .pictures import async_setup_pictures
from .protocol import Keys
from .services import async_setup_services
from .sleep_timer import SleepTimer
from .storage import PsychoTvStore
from .webhook import async_register_webhook

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [
    Platform.MEDIA_PLAYER,
    Platform.NOTIFY,
    Platform.NUMBER,
    Platform.SENSOR,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up what all TVs share."""
    async_setup_services(hass)
    async_setup_pictures(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PsychoTvConfigEntry) -> None:
    """Set up a TV.

    A TV that is off is normal, so this doesn't fail: the TV reaches us when it is on.
    """
    if CONF_KEY_HA not in entry.data:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="disconnected"
        )

    store = PsychoTvStore(hass, entry.entry_id)
    await store.async_load()
    coordinator = PsychoTvCoordinator(hass, entry)
    sleep_timer = SleepTimer(
        hass, entry, coordinator, store, entry.options.get(CONF_MEDIA_PLAYER)
    )
    panel = HomePanel(hass, entry, coordinator, store, sleep_timer)
    entry.runtime_data = PsychoTvRuntime(
        commands=CommandRunner(hass, entry, coordinator, panel, sleep_timer, store),
        coordinator=coordinator,
        panel=panel,
        sleep_timer=sleep_timer,
        store=store,
    )

    sleep_timer.async_setup()
    panel.async_start()
    async_register_webhook(hass, entry)
    await coordinator.async_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    @callback
    def _async_restore_sleep_timer(_hass: HomeAssistant) -> None:
        # It can end at once, and needs the media player then.
        sleep_timer.async_restore()

    entry.async_on_unload(async_at_started(hass, _async_restore_sleep_timer))

    @callback
    def _async_stop(_event: Event) -> None:
        # Written at the very end, with everything that still comes in.
        store.async_schedule_save()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop)
    )

    async def _async_config_changed(_event: Event) -> None:
        # The language and the time zone change the texts.
        panel.async_schedule()
        if coordinator.data.online:
            await coordinator.async_tell_address()

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, _async_config_changed)
    )


async def async_unload_entry(hass: HomeAssistant, entry: PsychoTvConfigEntry) -> None:
    """Unload a TV."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    await entry.runtime_data.store.async_save()


async def async_remove_entry(hass: HomeAssistant, entry: PsychoTvConfigEntry) -> None:
    """Tell the TV that it was removed, and forget it."""
    await PsychoTvStore(hass, entry.entry_id).async_remove()
    if CONF_KEY_HA not in entry.data:
        return
    client = async_get_client(
        hass,
        entry.data[CONF_HOST],
        Keys(
            ha=bytes.fromhex(entry.data[CONF_KEY_HA]),
            tv=bytes.fromhex(entry.data[CONF_KEY_TV]),
        ),
    )
    try:
        await client.async_request("POST", "/v1/unpair", {}, timeout=HELLO_TIMEOUT)
    except PsychoTvError:
        # The TV is off. It finds out when nobody answers it any more.
        return

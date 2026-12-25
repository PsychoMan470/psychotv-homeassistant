"""Set up a Psycho TV from the screen: pair it, then choose its devices."""

from collections.abc import Mapping
from ipaddress import IPv4Address
import logging
import re
from typing import Any, override

import probatio
from yarl import URL

from homeassistant.components import webhook
from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    FlowType,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_ICON, CONF_NAME, CONF_WEBHOOK_ID
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    EntityWithDeviceFilterSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .addresses import is_home_network
from .client import (
    NotPaired,
    Pairing,
    PairingClosed,
    PsychoTvError,
    Refused,
    UnsupportedVersion,
    WrongCode,
    async_get_client,
    async_start_pairing,
)
from .const import (
    CONF_CODE,
    CONF_DEVICES,
    CONF_HA_NAME,
    CONF_HA_URL,
    CONF_KEY_HA,
    CONF_KEY_TV,
    CONF_MEDIA_PLAYER,
    DEVICE_DOMAINS,
    DOMAIN,
    ICON_AUTO,
    ICONS,
    MAX_CODE_LENGTH,
    MAX_DEVICES,
    MAX_ITEM_NAME,
    PROTOCOL_VERSION,
)
from .helpers import async_get_local_url
from .panel import PanelDevice, panel_id
from .protocol import Keys, is_hex_id, normalize_code

_LOGGER = logging.getLogger(__name__)

DEFAULT_NAME = "Psycho TV"

# Names come from the network and end up in texts with Markdown.
_RE_NOT_IN_NAME = re.compile(r"[^\w '’\"״׳.,&+-]|_")
_RE_HOST = re.compile(r"[0-9A-Za-z._:%-]{1,253}")


def _safe_name(value: object) -> str:
    """Return a name that is safe to show, or the default one."""
    if not isinstance(value, str):
        return DEFAULT_NAME
    return " ".join(_RE_NOT_IN_NAME.sub(" ", value).split())[:60] or DEFAULT_NAME


def _parse_host(value: str) -> str | None:
    """Return the host in what the user typed, or None when there is none."""
    value = value.strip()
    if "://" not in value:
        value = f"http://[{value}]" if value.count(":") > 1 else f"http://{value}"
    try:
        host = URL(value).host
    except ValueError:
        return None
    return host if host and _RE_HOST.fullmatch(host) else None


def _error_for(err: PsychoTvError) -> tuple[str, str]:
    """Return the field and the text for something that went wrong."""
    if isinstance(err, WrongCode):
        return CONF_CODE, "wrong_code"
    if isinstance(err, PairingClosed):
        return "base", "pairing_closed"
    if isinstance(err, UnsupportedVersion):
        return "base", "unsupported_version"
    if isinstance(err, NotPaired):
        return CONF_CODE, "code_needed"
    if isinstance(err, Refused):
        return "base", "refused"
    return "base", "cannot_connect"


class PsychoTvConfigFlow(ConfigFlow, domain=DOMAIN):
    """Pair a TV, or repair the connection with a known one."""

    VERSION = 1

    _host: str
    _name: str

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> PsychoTvOptionsFlow:
        """Return the flow for the devices."""
        return PsychoTvOptionsFlow()

    @override
    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a TV that announces itself. Anyone can send such an announcement."""
        properties = discovery_info.properties
        tv_id = properties.get("id")
        host = next(
            (
                str(address)
                for address in discovery_info.ip_addresses
                if isinstance(address, IPv4Address) and is_home_network(address)
            ),
            None,
        )
        if (
            not is_hex_id(tv_id)
            or host is None
            or properties.get("v") != str(PROTOCOL_VERSION)
        ):
            return self.async_abort(reason="not_supported")

        if entry := await self.async_set_unique_id(tv_id):
            await self._async_check_new_address(entry, host)
        self._abort_if_unique_id_configured()
        if properties.get("pairing") != "1":
            # It comes back when its pairing screen opens.
            return self.async_abort(reason="pairing_closed")

        self._host = host
        self._name = _safe_name(properties.get("name"))
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_pair()

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the code of a discovered TV."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = await self._async_pair(
                self._host, user_input[CONF_CODE], errors, tv_id=self.unique_id
            )
            if data:
                return self.async_create_entry(title=self._name, data=data)
        return self.async_show_form(
            step_id="pair",
            data_schema=probatio.Schema({probatio.Required(CONF_CODE): str}),
            description_placeholders={"name": self._name},
            errors=errors,
        )

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the address and the code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if (host := _parse_host(user_input[CONF_HOST])) is None:
                errors[CONF_HOST] = "invalid_host"
            elif data := await self._async_pair(host, user_input[CONF_CODE], errors):
                return self.async_create_entry(title=self._name, data=data)
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Required(CONF_HOST): str,
                        probatio.Required(CONF_CODE): str,
                    }
                ),
                user_input,
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """The TV doesn't know this connection any more."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new code."""
        return await self._async_step_known_tv(
            "reauth_confirm", self._get_reauth_entry(), user_input
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address, or pair again with a new code."""
        return await self._async_step_known_tv(
            "reconfigure", self._get_reconfigure_entry(), user_input
        )

    async def _async_step_known_tv(
        self, step_id: str, entry: ConfigEntry, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Update a known TV. Only a new address goes without a code."""
        is_reconfigure = step_id == "reconfigure"
        errors: dict[str, str] = {}
        if user_input is not None:
            code = user_input.get(CONF_CODE, "")
            data: dict[str, str] | None = None
            if (host := _parse_host(user_input[CONF_HOST])) is None:
                errors[CONF_HOST] = "invalid_host"
            elif code or not is_reconfigure:
                data = await self._async_pair(host, code, errors, tv_id=entry.unique_id)
            elif CONF_KEY_HA not in entry.data:
                errors[CONF_CODE] = "code_needed"
            else:
                try:
                    is_this_tv = await self._async_is_at(entry, host)
                except PsychoTvError as err:
                    field, error = _error_for(err)
                    errors[field] = error
                else:
                    if is_this_tv:
                        data = {CONF_HOST: host}
                    else:
                        errors["base"] = "wrong_tv"
            if data:
                return self.async_update_reload_and_abort(entry, data_updates=data)

        code_field = probatio.Optional if is_reconfigure else probatio.Required
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {probatio.Required(CONF_HOST): str, code_field(CONF_CODE): str}
                ),
                {CONF_HOST: entry.data[CONF_HOST], **(user_input or {})},
            ),
            description_placeholders={"name": _safe_name(entry.title)},
            errors=errors,
        )

    @override
    async def async_on_create_entry(self, result: ConfigFlowResult) -> ConfigFlowResult:
        """Go on with the devices, now that the TV is paired and saved."""
        options = await self.hass.config_entries.options.async_init(
            result["result"].entry_id
        )
        result["next_flow"] = (FlowType.OPTIONS_FLOW, options["flow_id"])
        return result

    async def _async_pair(
        self,
        host: str,
        code: str,
        errors: dict[str, str],
        *,
        tv_id: str | None = None,
    ) -> dict[str, str] | None:
        """Pair, and return the data to save. Without a result, errors says why."""
        code = normalize_code(code)
        if len(code) != MAX_CODE_LENGTH:
            errors[CONF_CODE] = "invalid_code"
            return None
        try:
            ha_url = async_get_local_url(self.hass)
        except NoURLAvailableError:
            errors["base"] = "no_url"
            return None

        try:
            pairing = await async_start_pairing(self.hass, host)
            if tv_id is None:
                await self._async_abort_if_known(pairing)
            elif pairing.tv_id != tv_id:
                errors["base"] = "wrong_tv"
                return None
            told = {
                CONF_HA_NAME: self.hass.config.location_name,
                CONF_HA_URL: ha_url,
                CONF_WEBHOOK_ID: webhook.async_generate_id(),
            }
            keys = await pairing.async_finish(self.hass, code, **told)
        except PsychoTvError as err:
            _LOGGER.debug("Pairing failed: %s", type(err).__name__)
            field, error = _error_for(err)
            errors[field] = error
            return None

        self._name = _safe_name(pairing.name)
        return {
            CONF_HOST: host,
            CONF_KEY_HA: keys.ha.hex(),
            CONF_KEY_TV: keys.tv.hex(),
            **told,
        }

    async def _async_abort_if_known(self, pairing: Pairing) -> None:
        """Stop before the TV forgets a connection that works."""
        await self.async_set_unique_id(pairing.tv_id, raise_on_progress=False)
        self._abort_if_unique_id_configured()

    async def _async_is_at(self, entry: ConfigEntry, host: str) -> bool:
        """Check with the key that the TV of the entry is at this address."""
        client = async_get_client(
            self.hass,
            host,
            Keys(
                ha=bytes.fromhex(entry.data[CONF_KEY_HA]),
                tv=bytes.fromhex(entry.data[CONF_KEY_TV]),
            ),
        )
        return (await client.async_hello()).tv_id == entry.unique_id

    def _connection(self, entry: ConfigEntry) -> list[Any] | None:
        """Return where and how a TV is connected, or None when it was removed."""
        if self.hass.config_entries.async_get_entry(entry.entry_id) is None:
            return None
        keys = (CONF_HOST, CONF_KEY_HA, CONF_KEY_TV, CONF_WEBHOOK_ID)
        return [entry.data.get(key) for key in keys]

    async def _async_still_answers(self, entry: ConfigEntry) -> bool:
        """Check if the TV of the entry is where it was."""
        try:
            return await self._async_is_at(entry, entry.data[CONF_HOST])
        except Refused:
            # Signed too, so it is there.
            return True
        except PsychoTvError:
            return False

    async def _async_check_new_address(self, entry: ConfigEntry, host: str) -> None:
        """Follow a known TV to a new address, but only when it proves who it is.

        Another device can announce itself as this TV and pass everything on to the
        real one. So a TV that still answers where it was has not moved.
        """

        if CONF_KEY_HA not in entry.data or entry.data[CONF_HOST] == host:
            return
        before = self._connection(entry)
        if await self._async_still_answers(entry) or self._connection(entry) != before:
            return
        try:
            is_this_tv = await self._async_is_at(entry, host)
        except PsychoTvError as err:
            _LOGGER.debug("Announced address not used: %s", type(err).__name__)
            return
        # The user or the TV can have changed or removed it in the meantime.
        if is_this_tv and self._connection(entry) == before:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_HOST: host}
            )
            self.hass.config_entries.async_schedule_reload(entry.entry_id)


class PsychoTvOptionsFlow(OptionsFlowWithReload):
    """Choose the devices of the Home panel."""

    _devices: list[PanelDevice]
    _media_player: str | None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the devices, their order, and the TV in Home Assistant."""
        options = self.config_entry.options
        known = {
            device["entity_id"]: PanelDevice(**device)
            for device in options.get(CONF_DEVICES, [])
        }
        errors: dict[str, str] = {}
        if user_input is not None:
            entity_ids = list(dict.fromkeys(user_input.get(CONF_DEVICES, [])))
            if len(entity_ids) > MAX_DEVICES:
                errors[CONF_DEVICES] = "too_many_devices"
            else:
                self._media_player = user_input.get(CONF_MEDIA_PLAYER)
                self._devices = [
                    known.get(entity_id)
                    or PanelDevice(panel_id(self.hass, entity_id), entity_id)
                    for entity_id in entity_ids
                ]
                if not self._devices:
                    return self._async_save()
                return await self.async_step_names()

        own_entities = [
            entity.entity_id
            for entity in er.async_entries_for_config_entry(
                er.async_get(self.hass), self.config_entry.entry_id
            )
        ]
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Optional(CONF_DEVICES): EntitySelector(
                            EntitySelectorConfig(
                                exclude_entities=own_entities,
                                filter=EntityWithDeviceFilterSelectorConfig(
                                    domain=DEVICE_DOMAINS
                                ),
                                multiple=True,
                                reorder=True,
                            )
                        ),
                        probatio.Optional(CONF_MEDIA_PLAYER): EntitySelector(
                            EntitySelectorConfig(
                                exclude_entities=own_entities,
                                filter=EntityWithDeviceFilterSelectorConfig(
                                    domain=MEDIA_PLAYER_DOMAIN
                                ),
                            )
                        ),
                    }
                ),
                user_input
                or {
                    CONF_DEVICES: list(known),
                    CONF_MEDIA_PLAYER: options.get(CONF_MEDIA_PLAYER),
                },
            ),
            description_placeholders={"limit": str(MAX_DEVICES)},
            errors=errors,
            last_step=False,
        )

    async def async_step_names(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Give the devices another name or icon. All of it is optional."""
        if user_input is not None:
            self._devices = [
                PanelDevice(
                    device.id,
                    device.entity_id,
                    name=answers.get(CONF_NAME, "").strip()[:MAX_ITEM_NAME],
                    icon=answers.get(CONF_ICON, ICON_AUTO),
                )
                for number, device in enumerate(self._devices, 1)
                for answers in (user_input.get(f"device_{number}", {}),)
            ]
            return self._async_save()

        schema: dict[Any, Any] = {}
        placeholders: dict[str, str] = {}
        for number, device in enumerate(self._devices, 1):
            state = self.hass.states.get(device.entity_id)
            key = f"device_{number}"
            placeholders[key] = _safe_name(state.name if state else device.entity_id)
            schema[probatio.Required(key)] = section(
                probatio.Schema(
                    {
                        probatio.Optional(
                            CONF_NAME, description={"suggested_value": device.name}
                        ): TextSelector(),
                        probatio.Required(
                            CONF_ICON, default=device.icon
                        ): SelectSelector(
                            SelectSelectorConfig(
                                mode=SelectSelectorMode.DROPDOWN,
                                options=[ICON_AUTO, *ICONS],
                                translation_key="icon",
                            )
                        ),
                    }
                ),
                {"collapsed": not (device.name or device.icon != ICON_AUTO)},
            )
        return self.async_show_form(
            step_id="names",
            data_schema=probatio.Schema(schema),
            description_placeholders=placeholders,
        )

    @callback
    def _async_save(self) -> ConfigFlowResult:
        """Save the options."""
        options: dict[str, Any] = {
            CONF_DEVICES: [device.as_dict() for device in self._devices]
        }
        if self._media_player:
            options[CONF_MEDIA_PLAYER] = self._media_player
        return self.async_create_entry(data=options)

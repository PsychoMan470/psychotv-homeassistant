"""What the TV sends to Home Assistant."""

from http import HTTPStatus
import logging
import time
from typing import Any

from aiohttp.web import Request, Response

from homeassistant.components import webhook
from homeassistant.const import CONF_WEBHOOK_ID
from homeassistant.core import HomeAssistant, callback
from homeassistant.util.json import json_loads

from .client import encode_body
from .const import CONF_KEY_HA, CONF_KEY_TV, DOMAIN
from .coordinator import PsychoTvConfigEntry
from .protocol import (
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIME,
    MAX_JSON_BYTES,
    MAX_TIME_DIFFERENCE,
    Keys,
    is_request_signed,
    parse_request_headers,
    sign_answer,
)

_LOGGER = logging.getLogger(__name__)


async def _async_read_body(request: Request) -> bytes | None:
    """Read the body, or return None when it is too large."""
    body = bytearray()
    while chunk := await request.content.read(MAX_JSON_BYTES + 1):
        body += chunk
        if len(body) > MAX_JSON_BYTES:
            return None
    return bytes(body)


@callback
def async_register_webhook(hass: HomeAssistant, entry: PsychoTvConfigEntry) -> None:
    """Listen to the TV until the entry is unloaded."""
    webhook_id = entry.data[CONF_WEBHOOK_ID]
    target = webhook.async_generate_path(webhook_id)
    keys = Keys(
        ha=bytes.fromhex(entry.data[CONF_KEY_HA]),
        tv=bytes.fromhex(entry.data[CONF_KEY_TV]),
    )

    async def _async_handle(
        _hass: HomeAssistant, _webhook_id: str, request: Request
    ) -> Response:
        """Check a message from the TV, act on it and sign the answer."""
        headers = parse_request_headers(
            request.headers.get(HEADER_TIME),
            request.headers.get(HEADER_NONCE),
            request.headers.get(HEADER_SIGNATURE),
        )
        if (
            headers is None
            or (body := await _async_read_body(request)) is None
            or not is_request_signed(keys.tv, request.method, target, headers, body)
        ):
            return Response(status=HTTPStatus.UNAUTHORIZED)

        now = time.time()

        def _answer(status: HTTPStatus, answer: dict[str, Any]) -> Response:
            content = encode_body(answer)
            return Response(
                status=status,
                body=content,
                content_type="application/json",
                headers={
                    HEADER_SIGNATURE: sign_answer(
                        keys.ha, status, int(now), headers.nonce, content
                    ),
                    HEADER_TIME: str(int(now)),
                },
            )

        # Also remembered when the time is wrong, or it would work later.
        is_new = entry.runtime_data.store.nonces.add(headers.nonce, headers.time, now)
        if abs(now - headers.time) > MAX_TIME_DIFFERENCE:
            return _answer(HTTPStatus.UNAUTHORIZED, {"error": "time"})
        if not is_new:
            return _answer(HTTPStatus.UNAUTHORIZED, {"error": "repeat"})

        try:
            message = json_loads(body)
            if not isinstance(message, dict):
                raise ValueError("Not an object")  # noqa: TRY004, TRY301
            if message.get("type") == "command":
                # A recorded command must not work again after a power cut either.
                entry.runtime_data.store.async_schedule_save()
            _async_dispatch(hass, entry, message)
        except ValueError:
            return _answer(HTTPStatus.BAD_REQUEST, {"error": "body"})
        return _answer(HTTPStatus.OK, {"ok": True})

    webhook.async_register(
        hass,
        DOMAIN,
        entry.title,
        webhook_id,
        _async_handle,
        local_only=True,
        allowed_methods=["POST"],
    )
    entry.async_on_unload(lambda: webhook.async_unregister(hass, webhook_id))


@callback
def _async_dispatch(
    hass: HomeAssistant, entry: PsychoTvConfigEntry, message: dict[str, Any]
) -> None:
    """Act on a message. Anything that takes time goes on after the answer.

    Raises:
        ValueError: If the message can't be read.
    """
    runtime = entry.runtime_data
    match message.get("type"):
        case "playing":
            runtime.coordinator.async_handle_playing(message)
        case "command":
            runtime.coordinator.async_handle_command()
            runtime.commands.async_handle(message)
        case "hello":
            runtime.coordinator.async_handle_hello(message)
            runtime.panel.async_schedule(everything=True)
        case "unpair":
            _LOGGER.info("The TV was disconnected from Home Assistant on the TV")
            # Without the keys the setup asks the user to pair again.
            hass.config_entries.async_update_entry(
                entry,
                data={
                    key: value
                    for key, value in entry.data.items()
                    if key not in (CONF_KEY_HA, CONF_KEY_TV, CONF_WEBHOOK_ID)
                },
            )
            hass.config_entries.async_schedule_reload(entry.entry_id)
        case _:
            raise ValueError("Unknown type")

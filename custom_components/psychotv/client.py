"""The connection from Home Assistant to a Psycho TV."""

import asyncio
from dataclasses import dataclass
from http import HTTPStatus
import json
import secrets
import time
from typing import Any

import aiohttp
from cryptography.hazmat.primitives.asymmetric import ec
from yarl import URL

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.json import json_loads

from . import const
from .protocol import (
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIME,
    MAX_JSON_BYTES,
    Keys,
    decode_public_key,
    derive_keys,
    encode_public_key,
    is_answer_signed,
    is_hex_id,
    parse_time,
    sign_request,
)

MAX_ART_BYTES = 2 * 1024 * 1024

FINISH_TIMEOUT = 15
HELLO_TIMEOUT = 4
REQUEST_TIMEOUT = 8


class PsychoTvError(Exception):
    """Base of everything that can go wrong with a TV."""


class CannotConnect(PsychoTvError):
    """The TV did not answer, or something else answered."""


class NotSigned(CannotConnect):
    """The answer has no signature of this TV, so what it says may be made up."""

    def __init__(self, status: int) -> None:
        """Remember the status."""
        super().__init__("The answer is not signed by this TV")
        self.status = status


class NotPaired(PsychoTvError):
    """The TV does not know this connection."""


class PairingClosed(PsychoTvError):
    """The TV is not on its pairing screen, or its code is used up."""


class UnsupportedVersion(PsychoTvError):
    """The TV speaks another version of the protocol."""


class WrongCode(PsychoTvError):
    """The TV did not accept the code."""


class Refused(PsychoTvError):
    """The TV understood the request and said no."""

    def __init__(self, status: int, error: str) -> None:
        """Keep the reason."""
        super().__init__(f"{status} {error}")
        self.status = status
        self.error = error


@dataclass(frozen=True, slots=True)
class Hello:
    """What a TV says about itself."""

    tv_id: str
    name: str
    app_version: str
    screen_on: bool
    overlay: bool
    speak: bool
    # What is playing, not checked yet. None when the TV didn't say it.
    playing: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class _Answer:
    """An answer, not checked yet."""

    status: int
    time: str | None
    signature: str | None
    body: bytes


def text(value: object, limit: int) -> str:
    """Return the value when it is a text, without spaces around it."""
    return value.strip()[:limit] if isinstance(value, str) else ""


def _json_object(body: bytes) -> dict[str, Any]:
    """Read an answer that has to be a JSON object."""
    try:
        value = json_loads(body)
    except ValueError as err:
        raise CannotConnect("The answer is not JSON") from err
    if not isinstance(value, dict):
        raise CannotConnect("The answer is not an object")
    return value


def encode_body(body: dict[str, Any] | None) -> bytes:
    """Return the bytes that are sent and signed."""
    if body is None:
        return b""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


async def _async_send(
    session: aiohttp.ClientSession,
    host: str,
    method: str,
    target: str,
    body: bytes,
    headers: dict[str, str],
    *,
    limit: int,
    timeout: float,
) -> _Answer:
    """Send one request and read the answer, up to the limit."""
    if body:
        headers = {**headers, "Content-Type": "application/json; charset=utf-8"}
    path, _, query = target.partition("?")
    try:
        # Nothing is encoded again, the signature covers the target as it is sent.
        url = URL.build(
            scheme="http",
            host=host,
            port=const.PORT,
            path=path,
            query_string=query,
            encoded=True,
        )
        async with session.request(
            method,
            url,
            data=body or None,
            headers={**headers, "Accept-Encoding": "identity", "Connection": "close"},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            content = bytearray()
            async for chunk in response.content.iter_chunked(16 * 1024):
                content += chunk
                if len(content) > limit:
                    raise CannotConnect("The answer is too large")
            return _Answer(
                response.status,
                response.headers.get(HEADER_TIME),
                response.headers.get(HEADER_SIGNATURE),
                bytes(content),
            )
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as err:
        raise CannotConnect(type(err).__name__) from err


class PsychoTvClient:
    """Sends signed requests to a TV and checks its answers."""

    def __init__(self, session: aiohttp.ClientSession, host: str, keys: Keys) -> None:
        """Set up the client. Nothing is sent yet."""
        self._session = session
        self._host = host
        self._keys = keys
        # Our time plus this is the time of the TV, once it said its clock is different.
        self._clock_difference = 0

    async def async_request(
        self,
        method: str,
        target: str,
        body: dict[str, Any] | None = None,
        *,
        limit: int = MAX_JSON_BYTES,
        timeout: float = REQUEST_TIMEOUT,
    ) -> bytes:
        """Send a signed request and return the body of a good answer."""
        content = encode_body(body)
        answer = await self._async_signed(method, target, content, limit, timeout)
        if (tv_time := self._other_time(answer)) is not None:
            self._clock_difference = tv_time - int(time.time())
            answer = await self._async_signed(method, target, content, limit, timeout)
        if answer.status == HTTPStatus.OK:
            return answer.body
        raise Refused(answer.status, self._error(answer))

    async def async_hello(self) -> Hello:
        """Ask the TV who it is and how it is doing."""
        data = _json_object(
            await self.async_request("GET", "/v1/hello", timeout=HELLO_TIMEOUT)
        )
        if not is_hex_id(data.get("id")):
            raise CannotConnect("The answer has no id")
        playing = data.get("playing")
        return Hello(
            tv_id=data["id"],
            name=text(data.get("name"), 60),
            app_version=text(data.get("app_version"), 40),
            screen_on=data.get("screen_on") is True,
            overlay=data.get("overlay") is not False,
            speak=data.get("speak") is True,
            playing=playing if isinstance(playing, dict) else None,
        )

    async def _async_signed(
        self, method: str, target: str, body: bytes, limit: int, timeout: float
    ) -> _Answer:
        """Send the request once and check the signature of the answer."""
        nonce = secrets.token_hex(16)
        now = int(time.time()) + self._clock_difference
        if parse_time(str(now)) is None:
            # The TV would refuse it like a wrong signature, not like a wrong time.
            self._clock_difference = 0
            now = max(0, int(time.time()))
        answer = await _async_send(
            self._session,
            self._host,
            method,
            target,
            body,
            {
                HEADER_NONCE: nonce,
                HEADER_SIGNATURE: sign_request(
                    self._keys.ha, method, target, now, nonce, body
                ),
                HEADER_TIME: str(now),
            },
            limit=limit,
            timeout=timeout,
        )
        if is_answer_signed(
            self._keys.tv,
            answer.status,
            answer.time,
            answer.signature,
            nonce,
            answer.body,
        ):
            return answer
        if answer.status == HTTPStatus.UNAUTHORIZED and answer.signature is None:
            raise NotPaired
        raise NotSigned(answer.status)

    @staticmethod
    def _error(answer: _Answer) -> str:
        """Return the reason in a signed answer."""
        try:
            return text(_json_object(answer.body).get("error"), 40)
        except CannotConnect:
            return ""

    def _other_time(self, answer: _Answer) -> int | None:
        """Return the time of the TV when it refused ours."""
        if answer.status == HTTPStatus.UNAUTHORIZED and self._error(answer) == "time":
            return parse_time(answer.time)
        return None


@dataclass(frozen=True, slots=True)
class Pairing:
    """A pairing the TV agreed to start. It works once, for a minute."""

    session: aiohttp.ClientSession
    host: str
    tv_id: str
    name: str
    private_key: ec.EllipticCurvePrivateKey
    ha_point: bytes
    tv_point: bytes
    pair_session: str

    async def async_finish(
        self,
        hass: HomeAssistant,
        code: str,
        *,
        ha_name: str,
        ha_url: str,
        webhook_id: str,
    ) -> Keys:
        """Prove the code to the TV and check that the TV knows it too."""

        def _derive() -> Keys:
            return derive_keys(
                self.private_key,
                tv_id=self.tv_id,
                session=self.pair_session,
                ha_point=self.ha_point,
                tv_point=self.tv_point,
                code=code,
            )

        keys = await hass.async_add_executor_job(_derive)
        client = PsychoTvClient(self.session, self.host, keys)
        try:
            async with asyncio.timeout(FINISH_TIMEOUT):
                await client.async_request(
                    "POST",
                    f"/v1/pair/finish?session={self.pair_session}",
                    {"ha_name": ha_name, "ha_url": ha_url, "webhook_id": webhook_id},
                    timeout=FINISH_TIMEOUT,
                )
        except TimeoutError as err:
            raise CannotConnect("The TV took too long") from err
        except NotPaired as err:
            raise WrongCode from err
        except (NotSigned, Refused) as err:
            if err.status in (HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND):
                raise PairingClosed from err
            raise
        return keys


async def async_start_pairing(hass: HomeAssistant, host: str) -> Pairing:
    """Ask the TV to start pairing."""
    session = async_get_clientsession(hass)
    private_key = ec.generate_private_key(ec.SECP256R1())
    ha_point, ha_pub = encode_public_key(private_key)
    answer = await _async_send(
        session,
        host,
        "POST",
        "/v1/pair/start",
        encode_body({"v": const.PROTOCOL_VERSION, "ha_pub": ha_pub}),
        {},
        limit=MAX_JSON_BYTES,
        timeout=REQUEST_TIMEOUT,
    )
    if answer.status == HTTPStatus.FORBIDDEN:
        raise PairingClosed
    if answer.status != HTTPStatus.OK:
        raise CannotConnect(f"Answer {answer.status}")
    data = _json_object(answer.body)
    if data.get("v") != const.PROTOCOL_VERSION:
        raise UnsupportedVersion
    if not is_hex_id(data.get("id")) or not is_hex_id(data.get("session")):
        raise CannotConnect("The answer has no id or no session")
    try:
        tv_point = decode_public_key(data.get("tv_pub"))
    except ValueError as err:
        raise CannotConnect("The answer has no usable key") from err
    return Pairing(
        session=session,
        host=host,
        tv_id=data["id"],
        name=text(data.get("name"), 60),
        private_key=private_key,
        ha_point=ha_point,
        tv_point=tv_point,
        pair_session=data["session"],
    )


def async_get_client(hass: HomeAssistant, host: str, keys: Keys) -> PsychoTvClient:
    """Return a client that uses the shared web session."""
    return PsychoTvClient(async_get_clientsession(hass), host, keys)

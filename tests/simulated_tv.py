"""A simulated Psycho TV: a real HTTP server that follows docs/protocol.md.

It deliberately shares no code with the integration. A mistake in the signatures of the
integration must not be repeated here, or the tests would not see it.
"""

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ClientSession, web
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

ALPHABET = "acdefhjkmnprtwxy3467"
KINDS = {"climate", "switch", "light", "cover", "info"}
ICONS = KINDS | {"lamp", "pc", "tv", "fan", "plug", "door", "boiler", "thermometer"}
LEVELS = {"ok", "warn", "alert"}
MEDIA_ACTIONS = {
    "play",
    "pause",
    "play_pause",
    "stop",
    "next",
    "previous",
    "seek",
    "forward",
    "rewind",
}
JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 400 + b"\xff\xd9"


def mac(key: bytes, message: bytes) -> bytes:
    """HMAC-SHA256."""
    return hmac.new(key, message, hashlib.sha256).digest()


def request_signature(
    key: bytes, method: str, target: str, when: int, nonce: str, body: bytes
) -> str:
    """Sign a request."""
    message = f"psychotv-req-v1\n{method}\n{target}\n{when}\n{nonce}\n".encode()
    return mac(key, message + hashlib.sha256(body).hexdigest().encode()).hex()


def answer_signature(
    key: bytes, status: int, when: int, nonce: str, body: bytes
) -> str:
    """Sign an answer."""
    message = f"psychotv-res-v1\n{status}\n{when}\n{nonce}\n".encode()
    return mac(key, message + hashlib.sha256(body).hexdigest().encode()).hex()


def pairing_keys(
    *,
    code: str,
    tv_id: str,
    session: str,
    ha_pub: bytes,
    tv_pub: bytes,
    shared_secret: bytes,
) -> tuple[bytes, bytes]:
    """Compute key_ha and key_tv, with HKDF written out."""
    parts = [b"psychotv-pair-v1", tv_id.encode(), session.encode(), ha_pub + tv_pub]
    transcript = hashlib.sha256(b"\x00".join(parts)).digest()
    stretched = hashlib.pbkdf2_hmac("sha256", code.encode(), transcript, 100000, 32)
    extracted = mac(stretched, shared_secret)
    root = mac(extracted, b"psychotv-root-v1" + transcript + b"\x01")
    return mac(root, b"ha-to-tv"), mac(root, b"tv-to-ha")


def length(value: str) -> int:
    """Count like the TV does, in UTF-16 units."""
    return len(value.encode("utf-16-le")) // 2


class BadBody(Exception):
    """The body is not what the protocol says."""


def need(condition: object) -> None:
    """Refuse a body that breaks a rule."""
    if not condition:
        raise BadBody


def _text(body: dict[str, Any], key: str, limit: int) -> str:
    value = body.get(key, "")
    need(isinstance(value, str) and length(value) <= limit)
    return value


@dataclass
class Answer:
    """What Home Assistant answered to the TV."""

    status: int
    body: dict[str, Any] | None
    signed: bool


@dataclass
class SimulatedTv:
    """The TV."""

    tv_id: str = "0123456789abcdef0123456789abcdef"
    name: str = "Living room TV"
    app_version: str = "1.6.0"
    screen_on: bool = True
    overlay: bool = True
    speak: bool = False
    # How wrong the clock of the TV is, in seconds.
    clock_error: int = 0

    code: str | None = None
    wrong_codes: int = 0
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)

    key_ha: bytes | None = None
    key_tv: bytes | None = None
    ha_name: str | None = None
    ha_url: str | None = None
    webhook_id: str | None = None
    # What the TV learned about the clock of Home Assistant.
    ha_clock_difference: int = 0

    nonces: dict[str, float] = field(default_factory=dict)
    chips: dict[str, dict[str, str]] = field(default_factory=dict)
    panel: dict[str, Any] | None = None
    playing: bool = False
    # What the TV says is playing when it is asked. None: it can't read its player.
    now_playing: Any = field(default_factory=lambda: {"state": "idle"})
    art: bytes | None = None

    # Everything that was accepted: (path, body).
    received: list[tuple[str, Any]] = field(default_factory=list)
    # How often each status was answered.
    answers: list[int] = field(default_factory=list)
    # For misbehaving on purpose.
    forge_answers: bool = False
    replace_id: str | None = None
    refuse: Callable[[str, Any], bool] | None = None

    port: int = 0
    _runner: web.AppRunner | None = None

    # ------------------------------------------------------------- the TV itself

    async def start(self, port: int = 0, host: str = "127.0.0.1") -> None:
        """Listen, on this machine only."""
        app = web.Application(client_max_size=1024 * 1024)
        app.router.add_route("*", "/{path:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host, port)
        await site.start()
        self.port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        """Unplug the TV. Its memory stays."""
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    def open_pairing(self) -> str:
        """Show a code."""
        self.code = "".join(secrets.choice(ALPHABET) for _ in range(7))
        self.wrong_codes = 0
        return self.code

    def close_pairing(self) -> None:
        """Leave the pairing screen."""
        self.code = None
        self.sessions.clear()

    def restart_app(self) -> None:
        """Forget what the app only keeps in memory."""
        self.chips.clear()
        self.panel = None
        self.playing = False
        self.now_playing = {"state": "idle"}

    def forget(self) -> None:
        """Forget the connection."""
        self.key_ha = self.key_tv = None

    def bodies(self, path: str) -> list[Any]:
        """Return what came in at a path."""
        return [body for known, body in self.received if known == path]

    @property
    def now(self) -> int:
        """Return the time on the clock of the TV."""
        return int(time.time()) + self.clock_error

    # ------------------------------------------------------------- Home Assistant to TV

    async def _handle(self, request: web.Request) -> web.Response:
        target = request.raw_path
        body = await request.read()
        if target == "/v1/pair/start" and request.method == "POST":
            response = self._pair_start(body)
        elif request.path == "/v1/pair/finish" and request.method == "POST":
            response = self._pair_finish(request, target, body)
        else:
            response = self._signed_request(request, target, body)
        self.answers.append(response.status)
        return response

    def _pair_start(self, body: bytes) -> web.Response:
        if self.code is None:
            return web.Response(status=403)
        message = json.loads(body)
        ha_pub = base64.b64decode(message["ha_pub"], validate=True)
        if message["v"] != 1 or len(ha_pub) != 65 or ha_pub[0] != 4:
            return web.Response(status=400)
        ha_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ha_pub)
        private_key = ec.generate_private_key(ec.SECP256R1())
        tv_pub = private_key.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        )
        session = secrets.token_hex(16)
        while len(self.sessions) >= 4:
            del self.sessions[next(iter(self.sessions))]
        self.sessions[session] = {
            "ha_pub": ha_pub,
            "secret": private_key.exchange(ec.ECDH(), ha_key),
            "started": time.monotonic(),
            "tv_pub": tv_pub,
        }
        return web.json_response(
            {
                "v": 1,
                "id": self.replace_id or self.tv_id,
                "name": self.name,
                "session": session,
                "tv_pub": base64.b64encode(tv_pub).decode(),
            }
        )

    def _pair_finish(
        self, request: web.Request, target: str, body: bytes
    ) -> web.Response:
        if self.code is None:
            return web.Response(status=403)
        session = request.query.get("session", "")
        known = self.sessions.get(session)
        if known is None or time.monotonic() - known["started"] > 60:
            return web.Response(status=404)
        key_ha, key_tv = pairing_keys(
            code=self.code,
            tv_id=self.tv_id,
            session=session,
            ha_pub=known["ha_pub"],
            tv_pub=known["tv_pub"],
            shared_secret=known["secret"],
        )
        nonce, refusal = self._check(request, target, body, key_ha, key_tv)
        if refusal is not None:
            if refusal.headers.get("X-PsychoTV-Signature") is None:
                del self.sessions[session]
                self.wrong_codes += 1
                if self.wrong_codes >= 5:
                    self.open_pairing()
            return refusal
        del self.sessions[session]
        message = json.loads(body)
        url = urlsplit(message["ha_url"])
        if url.scheme not in ("http", "https") or not url.hostname or url.path:
            return self._answer(400, {"error": "body"}, nonce, key_tv)
        need(len(message["webhook_id"]) == 64)
        self.key_ha, self.key_tv = key_ha, key_tv
        self.ha_name, self.ha_url = message["ha_name"], message["ha_url"]
        self.webhook_id = message["webhook_id"]
        self.ha_clock_difference = 0
        self.close_pairing()
        self.received.append(("/v1/pair/finish", message))
        return self._answer(200, {"ok": True}, nonce, key_tv)

    def _check(
        self,
        request: web.Request,
        target: str,
        body: bytes,
        key_ha: bytes,
        key_tv: bytes,
    ) -> tuple[str, web.Response | None]:
        """Check in the order of the protocol."""
        headers = request.headers
        when = headers.get("X-PsychoTV-Time", "")
        nonce = headers.get("X-PsychoTV-Nonce", "")
        signature = headers.get("X-PsychoTV-Signature", "")
        if (
            re.fullmatch(r"[0-9]{1,12}", when) is None
            or len(nonce) != 32
            or set(nonce) - set("0123456789abcdef")
            or not hmac.compare_digest(
                signature,
                request_signature(
                    key_ha, request.method, target, int(when), nonce, body
                ),
            )
        ):
            return nonce, web.Response(status=401)
        # On its own clock: the times until which each nonce is remembered.
        now = self.now
        is_repeated = self.nonces.get(nonce, now) > now
        if not is_repeated:
            self.nonces[nonce] = max(now, int(when)) + 600
        if abs(int(when) - now) > 300:
            return nonce, self._answer(401, {"error": "time"}, nonce, key_tv)
        if is_repeated:
            return nonce, self._answer(401, {"error": "repeat"}, nonce, key_tv)
        return nonce, None

    def _answer(
        self, status: int, body: dict[str, Any] | bytes, nonce: str, key_tv: bytes
    ) -> web.Response:
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        when = self.now
        signature = answer_signature(key_tv, status, when, nonce, content)
        if self.forge_answers:
            signature = signature[::-1]
        return web.Response(
            status=status,
            body=content,
            content_type="image/jpeg"
            if isinstance(body, bytes)
            else "application/json",
            headers={
                "X-PsychoTV-Time": str(when),
                "X-PsychoTV-Signature": signature,
            },
        )

    def _signed_request(
        self, request: web.Request, target: str, body: bytes
    ) -> web.Response:
        if self.key_ha is None or self.key_tv is None:
            return web.Response(status=401)
        key_tv = self.key_tv
        nonce, refusal = self._check(request, target, body, self.key_ha, key_tv)
        if refusal is not None:
            return refusal
        try:
            message = json.loads(body) if body else None
            need(not (self.refuse and self.refuse(target, message)))
            status, answer = self._act(request.method, target, message)
        except BadBody, ValueError, KeyError, TypeError:
            status, answer = 400, {"error": "body"}
        if status == 200:
            self.received.append((target, message))
        return self._answer(status, answer, nonce, key_tv)

    def _act(
        self, method: str, target: str, body: Any
    ) -> tuple[int, dict[str, Any] | bytes]:
        """Do what Home Assistant asks, strictly."""
        ok = (200, {"ok": True})
        match method, target:
            case "GET", "/v1/hello":
                hello = {
                    "v": 1,
                    "id": self.replace_id or self.tv_id,
                    "name": self.name,
                    "app_version": self.app_version,
                    "screen_on": self.screen_on,
                    "overlay": self.overlay,
                    "speak": self.speak,
                    "something_new": 1,
                }
                if isinstance(self.now_playing, dict):
                    hello["playing"] = {**self.now_playing, "clock": self.now}
                elif self.now_playing is not None:
                    hello["playing"] = self.now_playing
                return 200, hello
            case "GET", "/art.jpg":
                return (404, {"error": "none"}) if self.art is None else (200, self.art)
            case "POST", "/v1/update":
                url = urlsplit(body["ha_url"])
                need(url.scheme in ("http", "https") and url.hostname and not url.path)
                self.ha_name, self.ha_url = body["ha_name"], body["ha_url"]
                return ok
            case "POST", "/v1/unpair":
                self.forget()
                return ok
            case "POST", "/notify":
                self._check_card(body)
                if not self.overlay:
                    return 503, {"error": "overlay"}
                return ok
            case "POST", "/status":
                chip_id, text = _text(body, "id", 32), _text(body, "text", 40)
                need(chip_id and body.get("level", "ok") in LEVELS)
                if not text:
                    self.chips.pop(chip_id, None)
                elif chip_id in self.chips or len(self.chips) < 4:
                    self.chips[chip_id] = {"text": text, "level": body["level"]}
                return ok
            case "POST", "/media":
                need(body["action"] in MEDIA_ACTIONS)
                if not self.playing:
                    return 409, {"error": "nothing playing"}
                return ok
            case "POST", "/home":
                self._check_panel(body)
                self.panel = body
                return ok
        return 404, {"error": "path"}

    @staticmethod
    def _check_card(body: dict[str, Any]) -> None:
        need(_text(body, "title", 120) or _text(body, "message", 500))
        need(3 <= body.get("duration", 10) <= 120)
        need(urlsplit(body.get("image", "http://x")).scheme in ("http", "https"))
        need(isinstance(body.get("speak", True), bool | str))
        actions = body.get("actions", [])
        need(len(actions) <= 2)
        for action in actions:
            need(_text(action, "id", 32) and _text(action, "label", 24))

    @staticmethod
    def _check_panel(body: dict[str, Any]) -> None:
        need(len(body["items"]) <= 12 and isinstance(body["clock"], int))
        need(isinstance(body["sleep"]["ends_at"], int))
        for item in body["items"]:
            need(_text(item, "id", 32) and _text(item, "name", 40))
            need(_text(item, "text", 80))
            need(item["kind"] in KINDS and item["level"] in LEVELS)
            need(isinstance(item["on"], bool))
            need(item.get("icon", "lamp") in ICONS)
            if "buttons" in item:
                need(item["kind"] == "switch" and item["on"])
                need(1 <= len(item["buttons"]) <= 2)
                for button in item["buttons"]:
                    need(_text(button, "id", 32) and _text(button, "label", 16))
                    need(isinstance(button.get("confirm", False), bool))
        need(len({item["id"] for item in body["items"]}) == len(body["items"]))

    # ------------------------------------------------------------- TV to Home Assistant

    def sign_message(
        self,
        body: bytes,
        *,
        when: int | None = None,
        nonce: str | None = None,
        target: str | None = None,
    ) -> dict[str, str]:
        """Return the headers for a message."""
        assert self.key_tv
        nonce = nonce or secrets.token_hex(16)
        when = self.now + self.ha_clock_difference if when is None else when
        target = target or f"/api/webhook/{self.webhook_id}"
        return {
            "Content-Type": "application/json; charset=utf-8",
            "X-PsychoTV-Nonce": nonce,
            "X-PsychoTV-Signature": request_signature(
                self.key_tv, "POST", target, when, nonce, body
            ),
            "X-PsychoTV-Time": str(when),
        }

    async def post(self, client: Any, body: bytes, headers: dict[str, str]) -> Answer:
        """Send bytes to the webhook and check the signature of the answer."""
        async with client.post(
            f"/api/webhook/{self.webhook_id}", data=body, headers=headers
        ) as response:
            content = await response.read()
            when = response.headers.get("X-PsychoTV-Time", "")
            signed = (
                self.key_ha is not None
                and when.isdecimal()
                and hmac.compare_digest(
                    response.headers.get("X-PsychoTV-Signature", ""),
                    answer_signature(
                        self.key_ha,
                        response.status,
                        int(when),
                        headers.get("X-PsychoTV-Nonce", ""),
                        content,
                    ),
                )
            )
            answer = Answer(
                response.status, json.loads(content) if content else None, signed
            )
            if signed and answer.body == {"error": "time"}:
                self.ha_clock_difference = int(when) - self.now
            return answer

    async def send(self, client: Any, message: dict[str, Any]) -> Answer:
        """Send a message like the TV does, with one more try for a wrong clock."""
        body = json.dumps(message, ensure_ascii=False).encode()
        answer = await self.post(client, body, self.sign_message(body))
        if answer.signed and answer.body == {"error": "time"}:
            answer = await self.post(client, body, self.sign_message(body))
        return answer

    async def command(self, client: Any, cmd: str, **values: Any) -> Answer:
        """Send a command."""
        return await self.send(client, {"type": "command", "cmd": cmd, **values})

    async def hello(self, client: Any) -> Answer:
        """Say hello."""
        return await self.send(
            client,
            {
                "type": "hello",
                "id": self.tv_id,
                "name": self.name,
                "app_version": self.app_version,
                "screen_on": self.screen_on,
            },
        )

    async def play(self, client: Any, state: str = "playing", **values: Any) -> Answer:
        """Say what is playing."""
        self.playing = state != "idle"
        if self.now_playing is not None:
            self.now_playing = {"state": state, **values}
        return await self.send(
            client,
            {
                "type": "playing",
                "state": state,
                "screen_on": self.screen_on,
                "clock": self.now,
                **values,
            },
        )


def ha_session(tv: SimulatedTv) -> ClientSession:
    """Return a client for a real Home Assistant, at the address it told the TV."""
    assert tv.ha_url
    return ClientSession(base_url=tv.ha_url)

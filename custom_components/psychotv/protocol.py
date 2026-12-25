"""Keys and signatures of the Psycho TV protocol, see docs/protocol.md.

Nothing in this module talks to the network or to Home Assistant.
"""

import base64
import binascii
from dataclasses import dataclass, field
import hashlib
import hmac
import re

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

HEADER_NONCE = "X-PsychoTV-Nonce"
HEADER_SIGNATURE = "X-PsychoTV-Signature"
HEADER_TIME = "X-PsychoTV-Time"

MAX_JSON_BYTES = 64 * 1024
MAX_TIME_DIFFERENCE = 300
NONCE_MEMORY = 600
# How often the nonces that are not needed any more are forgotten.
_CLEAN_SECONDS = 60

CODE_ALPHABET = "acdefhjkmnprtwxy3467"

_PBKDF2_ITERATIONS = 100_000
_POINT_BYTES = 65

_RE_HEX_32 = re.compile(r"[0-9a-f]{32}")
_RE_HEX_64 = re.compile(r"[0-9a-f]{64}")
_RE_TIME = re.compile(r"[0-9]{1,12}")


@dataclass(frozen=True, slots=True)
class Keys:
    """The two keys of a connection. They never show up in a repr."""

    ha: bytes = field(repr=False)
    tv: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class RequestSignature:
    """The three signature headers of a request, checked for their form only."""

    time: int
    nonce: str
    signature: str


def is_hex_id(value: object) -> bool:
    """Tell if the value has the form of a TV id, a session or a nonce."""
    return isinstance(value, str) and _RE_HEX_32.fullmatch(value) is not None


def normalize_code(code: str) -> str:
    """Return the code as both sides use it."""
    return "".join(char for char in code.lower() if char in CODE_ALPHABET)


def encode_public_key(private_key: ec.EllipticCurvePrivateKey) -> tuple[bytes, str]:
    """Return the public point, as bytes and as the text that is sent."""
    point = private_key.public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint
    )
    return point, base64.b64encode(point).decode()


def decode_public_key(value: object) -> bytes:
    """Return the point the other side sent.

    Raises:
        ValueError: If it is not an uncompressed point on the curve.
    """
    if not isinstance(value, str):
        raise ValueError("Not a public key")  # noqa: TRY004
    try:
        point = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as err:
        raise ValueError("Not base64") from err
    if len(point) != _POINT_BYTES or point[0] != 4:
        raise ValueError("Not an uncompressed point")
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    return point


def derive_keys(
    private_key: ec.EllipticCurvePrivateKey,
    *,
    tv_id: str,
    session: str,
    ha_point: bytes,
    tv_point: bytes,
    code: str,
) -> Keys:
    """Compute the keys of a pairing. Slow on purpose: run it in the executor."""
    transcript = hashlib.sha256(
        b"psychotv-pair-v1\0"
        + tv_id.encode("ascii")
        + b"\0"
        + session.encode("ascii")
        + b"\0"
        + ha_point
        + tv_point
    ).digest()
    shared_secret = private_key.exchange(
        ec.ECDH(),
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), tv_point),
    )
    stretched_code = hashlib.pbkdf2_hmac(
        "sha256", code.encode("ascii"), transcript, _PBKDF2_ITERATIONS, 32
    )
    root = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=stretched_code,
        info=b"psychotv-root-v1" + transcript,
    ).derive(shared_secret)
    return Keys(
        ha=hmac.digest(root, b"ha-to-tv", "sha256"),
        tv=hmac.digest(root, b"tv-to-ha", "sha256"),
    )


def _sign(key: bytes, *parts: str, body: bytes) -> str:
    """Sign the lines and the body."""
    lines = "\n".join((*parts, hashlib.sha256(body).hexdigest()))
    return hmac.new(key, lines.encode(), hashlib.sha256).hexdigest()


def sign_request(
    key: bytes, method: str, target: str, time: int, nonce: str, body: bytes
) -> str:
    """Return the signature of a request."""
    return _sign(key, "psychotv-req-v1", method, target, str(time), nonce, body=body)


def sign_answer(key: bytes, status: int, time: int, nonce: str, body: bytes) -> str:
    """Return the signature of the answer to the request with this nonce."""
    return _sign(key, "psychotv-res-v1", str(status), str(time), nonce, body=body)


def parse_time(value: str | None) -> int | None:
    """Return the time in a header, or None when it is missing or malformed."""
    if value is None or _RE_TIME.fullmatch(value) is None:
        return None
    return int(value)


def parse_request_headers(
    time: str | None, nonce: str | None, signature: str | None
) -> RequestSignature | None:
    """Return the signature headers of a request, or None when they are malformed."""
    if (
        (seconds := parse_time(time)) is None
        or nonce is None
        or _RE_HEX_32.fullmatch(nonce) is None
        or signature is None
        or _RE_HEX_64.fullmatch(signature) is None
        # The signature covers the time as a number, so only one spelling is right.
        or str(seconds) != time
    ):
        return None
    return RequestSignature(seconds, nonce, signature)


def is_request_signed(
    key: bytes, method: str, target: str, headers: RequestSignature, body: bytes
) -> bool:
    """Check the signature of a request in constant time."""
    expected = sign_request(key, method, target, headers.time, headers.nonce, body)
    return hmac.compare_digest(expected, headers.signature)


def is_answer_signed(
    key: bytes,
    status: int,
    time: str | None,
    signature: str | None,
    nonce: str,
    body: bytes,
) -> bool:
    """Check the signature of an answer in constant time."""
    if (
        (seconds := parse_time(time)) is None
        or signature is None
        or _RE_HEX_64.fullmatch(signature) is None
        or str(seconds) != time
    ):
        return False
    return hmac.compare_digest(
        sign_answer(key, status, seconds, nonce, body), signature
    )


class NonceMemory:
    """Remembers the nonces of correctly signed requests, so none works twice.

    A message with a time in the future would become valid again later, so its nonce
    is kept until its time has passed too.
    """

    def __init__(self, seen: dict[str, float] | None = None) -> None:
        """Start with the nonces that were remembered before."""
        self._forget_at = dict(seen or {})
        self._cleaned_at: float | None = None

    def add(self, nonce: str, message_time: float, now: float) -> bool:
        """Remember a nonce. Returns False when it was seen before."""
        # Not every time: someone can send many messages that were recorded before.
        if self._cleaned_at is None or abs(now - self._cleaned_at) >= _CLEAN_SECONDS:
            self._cleaned_at = now
            self._forget_at = {
                known: forget_at
                for known, forget_at in self._forget_at.items()
                if forget_at > now
            }
        if self._forget_at.get(nonce, now) > now:
            return False
        self._forget_at[nonce] = max(now, message_time) + NONCE_MEMORY
        return True

    def as_dict(self) -> dict[str, float]:
        """Return what has to be remembered over a restart."""
        return dict(self._forget_at)

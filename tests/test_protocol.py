"""The keys and signatures, on both sides, against the shared test values."""

import base64
import json
from pathlib import Path
import time
from typing import Any

from cryptography.hazmat.primitives.asymmetric import ec
import pytest

from custom_components.psychotv import protocol

from . import simulated_tv

VECTORS = json.loads(
    (Path(__file__).parent.parent / "docs" / "protocol-vectors.json").read_text("utf-8")
)
PAIRING = VECTORS["pairing"]
KEYS = {"ha": bytes.fromhex(PAIRING["key_ha"]), "tv": bytes.fromhex(PAIRING["key_tv"])}


def _private(name: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int(PAIRING[name], 16), ec.SECP256R1())


def test_code() -> None:
    """A code is the same however it is typed."""
    assert protocol.normalize_code(PAIRING["code_typed"]) == PAIRING["code"]
    assert protocol.normalize_code(" acd 34-67\n") == "acd3467"
    # Characters that look like others are not in a code.
    assert protocol.normalize_code("0O1lI25s8B") == ""


def test_keys_of_the_integration() -> None:
    """The integration computes the shared values."""
    private = _private("ha_private")
    point, sent = protocol.encode_public_key(private)
    assert sent == PAIRING["ha_pub"]
    tv_point = protocol.decode_public_key(PAIRING["tv_pub"])
    keys = protocol.derive_keys(
        private,
        tv_id=PAIRING["id"],
        session=PAIRING["session"],
        ha_point=point,
        tv_point=tv_point,
        code=PAIRING["code"],
    )
    assert keys == protocol.Keys(KEYS["ha"], KEYS["tv"])
    assert "Keys()" in repr(keys)


def test_keys_of_the_simulated_tv() -> None:
    """The simulated TV computes them too, with its own code."""
    ha_pub = base64.b64decode(PAIRING["ha_pub"])
    secret = _private("tv_private").exchange(
        ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ha_pub)
    )
    assert secret.hex() == PAIRING["shared_secret"]
    assert simulated_tv.pairing_keys(
        code=PAIRING["code"],
        tv_id=PAIRING["id"],
        session=PAIRING["session"],
        ha_pub=ha_pub,
        tv_pub=base64.b64decode(PAIRING["tv_pub"]),
        shared_secret=secret,
    ) == (KEYS["ha"], KEYS["tv"])


@pytest.mark.parametrize(
    "sign", [protocol.sign_request, simulated_tv.request_signature]
)
@pytest.mark.parametrize(
    "request_", VECTORS["requests"], ids=lambda r: r["target"][:12]
)
def test_request_signatures(sign: Any, request_: dict[str, Any]) -> None:
    """Both sides sign requests the same way."""
    assert (
        sign(
            KEYS[request_["by"]],
            request_["method"],
            request_["target"],
            request_["time"],
            request_["nonce"],
            request_["body"].encode(),
        )
        == request_["signature"]
    )


@pytest.mark.parametrize("sign", [protocol.sign_answer, simulated_tv.answer_signature])
@pytest.mark.parametrize("answer", VECTORS["responses"], ids=lambda r: str(r["status"]))
def test_answer_signatures(sign: Any, answer: dict[str, Any]) -> None:
    """Both sides sign answers the same way."""
    assert (
        sign(
            KEYS[answer["by"]],
            answer["status"],
            answer["time"],
            answer["request_nonce"],
            answer["body"].encode(),
        )
        == answer["signature"]
    )


@pytest.mark.parametrize(
    "value",
    [
        None,
        5,
        "not base64!",
        base64.b64encode(b"\x04" + bytes(10)).decode(),
        base64.b64encode(b"\x02" + bytes(64)).decode(),
        # Has the right form, but is not on the curve.
        base64.b64encode(b"\x04" + b"\x01" * 64).decode(),
    ],
)
def test_bad_public_keys(value: object) -> None:
    """A key that is not a point on the curve is refused."""
    with pytest.raises(ValueError):
        protocol.decode_public_key(value)


@pytest.mark.parametrize(
    ("when", "nonce", "signature"),
    [
        (None, "a" * 32, "b" * 64),
        ("", "a" * 32, "b" * 64),
        ("-5", "a" * 32, "b" * 64),
        ("1e9", "a" * 32, "b" * 64),
        ("0100", "a" * 32, "b" * 64),
        ("١٢٣", "a" * 32, "b" * 64),
        ("9" * 13, "a" * 32, "b" * 64),
        ("100", None, "b" * 64),
        ("100", "A" * 32, "b" * 64),
        ("100", "a" * 31, "b" * 64),
        ("100", "a" * 32 + "\n", "b" * 64),
        ("100", "a" * 32, None),
        ("100", "a" * 32, "b" * 63),
        ("100", "a" * 32, "B" * 64),
    ],
)
def test_malformed_headers(
    when: str | None, nonce: str | None, signature: str | None
) -> None:
    """Malformed headers are refused before anything is computed."""
    assert protocol.parse_request_headers(when, nonce, signature) is None


def test_nonces() -> None:
    """A nonce works once, also when its message was from the future."""
    memory = protocol.NonceMemory()
    assert memory.add("a", 1000, 1000)
    assert not memory.add("a", 1000, 1500)
    assert memory.add("b", 1000, 1700)
    assert memory.as_dict() == {"b": 2300}
    # It can be there a little longer, but works again when it should.
    assert memory.add("b", 2301, 2301)
    assert memory.add("c", 2340, 2340)
    assert memory.add("b", 2901, 2901)
    memory = protocol.NonceMemory()
    assert memory.add("future", 9000, 1700)
    assert not protocol.NonceMemory(memory.as_dict()).add("future", 9000, 9100)


def test_many_old_nonces() -> None:
    """Forgetting takes no time for each message, and changes nothing."""
    memory = protocol.NonceMemory({f"{number:032x}": 9000 for number in range(20_000)})
    started = time.perf_counter()
    for number in range(20_000):
        assert memory.add(f"x{number}", 1000, 5000)
        assert not memory.add(f"x{number}", 1000, 5000)
    # It took minutes when everything was looked through each time.
    assert time.perf_counter() - started < 2
    # A clock that is set back doesn't make anything work again.
    assert not memory.add("x1", 1000, 1000)
    assert memory.add("x1", 1000, 5600)

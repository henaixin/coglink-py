"""P10-01 / P10-002: SM3 standard vector and SM2 encrypted-message layout."""

from __future__ import annotations

import base64
import os

from coglink.common import sm2


def _new_keypair() -> tuple[int, str]:
    """Random private key d and public key as 04||X||Y hex."""
    d = int.from_bytes(os.urandom(32), "big") % (sm2._N - 1) + 1
    point = sm2._point_mul(d, sm2._G)
    assert point is not None
    x, y = point
    x_hex = x.to_bytes(32, "big").hex()
    y_hex = y.to_bytes(32, "big").hex()
    return d, "04" + x_hex + y_hex


def _kdf(z: bytes, klen: int) -> bytes:
    out = bytearray()
    counter = 1
    while len(out) < klen:
        out += sm2.sm3(z + counter.to_bytes(4, "big"))
        counter += 1
    return bytes(out[:klen])


def _split(cipher: bytes) -> tuple[bytes, bytes, bytes]:
    """C1x||C1y (64) || C3 (32) || C2 (rest)."""
    return cipher[:64], cipher[64:96], cipher[96:]


def _kdf_input(d: int, c1: bytes) -> tuple[bytes, bytes]:
    point = sm2._point_mul(
        d, (int.from_bytes(c1[:32], "big"), int.from_bytes(c1[32:], "big"))
    )
    assert point is not None
    x2, y2 = point
    return x2.to_bytes(32, "big"), y2.to_bytes(32, "big")


def _decrypt(d: int, cipher: bytes) -> bytes:
    """Decryption lives only in the test, built on the module's curve arithmetic."""
    c1, c3, c2 = _split(cipher)
    x2, y2 = _kdf_input(d, c1)
    msg = bytes(a ^ b for a, b in zip(c2, _kdf(x2 + y2, len(c2)), strict=True))
    assert sm2.sm3(x2 + msg + y2) == c3
    return msg


def test_sm3_vector() -> None:
    assert sm2.sm3(b"abc").hex() == (
        "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
    )


def test_sm2_roundtrip() -> None:
    d, public_key = _new_keypair()
    for msg in (b"", os.urandom(1024)):
        cipher = sm2.sm2_encrypt(public_key, msg)
        assert len(cipher) == 96 + len(msg)
        assert _decrypt(d, cipher) == msg


def test_sm2_layout() -> None:
    d, public_key = _new_keypair()
    plain = b"P10-01 C1C3C2 layout probe"
    decoded = base64.b64decode(sm2.sm2_encrypt_b64(public_key, plain.decode()))

    # No 04 prefix, fixed-length C1, C2 tracks the plaintext length.
    assert decoded[0] != 0x04
    assert len(decoded) == 96 + len(plain)

    c1, c3, c2 = _split(decoded)
    x2, y2 = _kdf_input(d, c1)

    # C3 binds x2||msg||y2, so the C1C3C2 order is pinned, not just "decryptable".
    assert c3 == sm2.sm3(x2 + plain + y2)
    assert c2 == bytes(a ^ b for a, b in zip(plain, _kdf(x2 + y2, len(plain)), strict=True))

"""SM3 (GB/T 32905) and SM2 (GB/T 32918) encryption, standard library only.

The curve is the SM2 recommended parameter set (sm2p256v1).  The KDF is the
SM3 counter-mode KDF of GB/T 32918.4 (32-bit big-endian counter starting at 1).
Ciphertext layout is the C1||C3||C2 form without the 0x04 point prefix:
C1x(32) || C1y(32) || C3(32) || C2(len(msg)).
"""

from __future__ import annotations

import base64
import os

_MASK32 = 0xFFFFFFFF

# --- SM3 ---------------------------------------------------------------------

_IV = (
    0x7380166F,
    0x4914B2B9,
    0x172442D7,
    0xDA8A0600,
    0xA96F30BC,
    0x163138AA,
    0xE38DEE4D,
    0xB0FB0E4E,
)


def _rol(x: int, n: int) -> int:
    n &= 31
    return ((x << n) | (x >> (32 - n))) & _MASK32 if n else x & _MASK32


def _p0(x: int) -> int:
    return x ^ _rol(x, 9) ^ _rol(x, 17)


def _p1(x: int) -> int:
    return x ^ _rol(x, 15) ^ _rol(x, 23)


def _ff(j: int, x: int, y: int, z: int) -> int:
    if j < 16:
        return x ^ y ^ z
    return (x & y) | (x & z) | (y & z)


def _gg(j: int, x: int, y: int, z: int) -> int:
    if j < 16:
        return x ^ y ^ z
    return (x & y) | (~x & _MASK32 & z)


def _cf(v: tuple[int, ...], block: bytes) -> tuple[int, ...]:
    w = [int.from_bytes(block[i : i + 4], "big") for i in range(0, 64, 4)]
    for j in range(16, 68):
        w.append(
            _p1(w[j - 16] ^ w[j - 9] ^ _rol(w[j - 3], 15)) ^ _rol(w[j - 13], 7) ^ w[j - 6]
        )
    a, b, c, d, e, f, g, h = v
    for j in range(64):
        t = 0x79CC4519 if j < 16 else 0x7A879D8A
        ss1 = _rol((_rol(a, 12) + e + _rol(t, j % 32)) & _MASK32, 7)
        ss2 = ss1 ^ _rol(a, 12)
        tt1 = (_ff(j, a, b, c) + d + ss2 + (w[j] ^ w[j + 4])) & _MASK32
        tt2 = (_gg(j, e, f, g) + h + ss1 + w[j]) & _MASK32
        d, c, b, a = c, _rol(b, 9), a, tt1
        h, g, f, e = g, _rol(f, 19), e, _p0(tt2)
    return (v[0] ^ a, v[1] ^ b, v[2] ^ c, v[3] ^ d,
            v[4] ^ e, v[5] ^ f, v[6] ^ g, v[7] ^ h)


def sm3(data: bytes) -> bytes:
    """SM3 digest of *data*, 32 bytes (GB/T 32905)."""
    padded = bytearray(data)
    bit_len = len(data) * 8
    padded.append(0x80)
    padded.extend(b"\x00" * ((56 - len(padded) % 64) % 64))
    padded.extend(bit_len.to_bytes(8, "big"))
    v: tuple[int, ...] = _IV
    for off in range(0, len(padded), 64):
        v = _cf(v, bytes(padded[off : off + 64]))
    return b"".join(word.to_bytes(4, "big") for word in v)


# --- SM2 curve: sm2p256v1 ----------------------------------------------------

_P = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFF
_A = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFC
_B = 0x28E9FA9E9D9F5E344D5A9E4BCF6509A7F39789F515AB8F92DDBCBD414D940E93
_G = (
    0x32C4AE2C1F1981195F9904466A39C9948FE30BBFF2660BE1715A4589334C74C7,
    0xBC3736A2F4F6779C59BDCEE36B692153D0A9877CC62A474002DF32E52139F0A0,
)
_N = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFF7203DF6B21C6052B53BBF40939D54123

_Point = tuple[int, int]


def _point_add(p1: _Point | None, p2: _Point | None) -> _Point | None:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if x1 == x2 and y1 == y2:
        if y1 == 0:
            return None
        lam = (3 * x1 * x1 + _A) * pow(2 * y1, -1, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    return (x3, (lam * (x1 - x3) - y1) % _P)


def _point_mul(k: int, point: _Point) -> _Point | None:
    """Scalar multiplication over sm2p256v1 (double-and-add)."""
    result: _Point | None = None
    addend: _Point | None = point
    k %= _N
    while k:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return result


# --- SM2 encryption ----------------------------------------------------------


def _kdf(z: bytes, klen: int) -> bytes:
    """SM3 counter-mode KDF, 32-bit big-endian counter from 1."""
    out = bytearray()
    counter = 1
    while len(out) < klen:
        out += sm3(z + counter.to_bytes(4, "big"))
        counter += 1
    return bytes(out[:klen])


def _parse_public_key(public_key_hex: str) -> _Point:
    raw = public_key_hex.strip()
    if len(raw) == 130 and raw[:2].lower() == "04":
        raw = raw[2:]
    if len(raw) != 128:
        raise ValueError("SM2 public key must be 128 hex chars, or 130 with an 04 prefix")
    return (int(raw[:64], 16), int(raw[64:], 16))


def sm2_encrypt(public_key_hex: str, msg: bytes) -> bytes:
    """Encrypt *msg*; returns C1x||C1y||C3||C2 with no 04 prefix."""
    pub = _parse_public_key(public_key_hex)
    klen = len(msg)  # KDF output length in bytes
    while True:
        k = int.from_bytes(os.urandom(32), "big") % (_N - 1) + 1
        c1 = _point_mul(k, _G)
        shared = _point_mul(k, pub)
        if c1 is None or shared is None:  # unreachable for a valid public key
            raise ValueError("degenerate SM2 public key")
        x1, y1 = c1
        x2, y2 = shared
        x2b = x2.to_bytes(32, "big")
        y2b = y2.to_bytes(32, "big")
        mask = _kdf(x2b + y2b, klen)
        if klen and not any(mask):
            continue
        c2 = bytes(a ^ b for a, b in zip(msg, mask, strict=True))
        c3 = sm3(x2b + msg + y2b)
        return x1.to_bytes(32, "big") + y1.to_bytes(32, "big") + c3 + c2


def sm2_encrypt_b64(public_key_hex: str, text: str) -> str:
    """Encrypt *text* (UTF-8) and return the base64 of the raw ciphertext."""
    return base64.b64encode(sm2_encrypt(public_key_hex, text.encode("utf-8"))).decode("ascii")

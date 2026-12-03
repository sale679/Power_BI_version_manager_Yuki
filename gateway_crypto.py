"""Credentials of a gateway connection, encrypted for the gateway.

Power BI accepts credentials of an on-premises gateway data source only
encrypted with the public key of the gateway (GET gateways/{id} ->
publicKey {exponent, modulus}). The scheme is the one of Microsoft's
samples (PowerBI-Developer-Samples, "Encrypt credentials"), for keys
longer than 1024 bits:

- random AES-256 key (32 bytes) and HMAC-SHA256 key (64 bytes);
- message: algorithm choices [0, 0] + HMAC(choices + iv + cipher) + iv
  + AES-256-CBC/PKCS7(credentials JSON);
- keys: [0, 1] + aes key + hmac key, RSA-OAEP (SHA-256, MGF1-SHA-256)
  with the gateway key;
- result: base64(encrypted keys) + base64(message).

Python stdlib only: AES and OAEP are written out here (encryption only).
"""

import base64
import hashlib
import hmac
import json
import os

# ------------------------------------------------------------------ AES

_SBOX = [0] * 256


def _init_sbox() -> None:
    p = q = 1
    while True:
        # p * 3 in GF(2^8)
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        # q / 3
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q ^ (q << 1 | q >> 7) ^ (q << 2 | q >> 6) \
            ^ (q << 3 | q >> 5) ^ (q << 4 | q >> 4)
        _SBOX[p] = (x ^ 0x63) & 0xFF
        if p == 1:
            break
    _SBOX[0] = 0x63


_init_sbox()


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1


def _expand_key(key: bytes) -> list[list[int]]:
    """Round keys of AES-256 (15 x 16 bytes)."""
    nk, rounds = len(key) // 4, len(key) // 4 + 6
    words = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (rounds + 1)):
        t = list(words[i - 1])
        if i % nk == 0:
            t = t[1:] + t[:1]
            t = [_SBOX[b] for b in t]
            t[0] ^= rcon
            rcon = _xtime(rcon)
        elif nk > 6 and i % nk == 4:
            t = [_SBOX[b] for b in t]
        words.append([a ^ b for a, b in zip(words[i - nk], t)])
    return [sum(words[4 * r:4 * r + 4], []) for r in range(rounds + 1)]


def _encrypt_block(rk: list[list[int]], block: bytes) -> bytes:
    s = [b ^ k for b, k in zip(block, rk[0])]
    rounds = len(rk) - 1
    for r in range(1, rounds + 1):
        s = [_SBOX[b] for b in s]
        # ShiftRows (column-major state)
        s = [s[(i + 4 * (i % 4)) % 16] for i in range(16)]
        if r != rounds:
            out = []
            for c in range(4):
                a = s[4 * c:4 * c + 4]
                t = a[0] ^ a[1] ^ a[2] ^ a[3]
                out += [a[i] ^ t ^ _xtime(a[i] ^ a[(i + 1) % 4])
                        for i in range(4)]
            s = out
        s = [b ^ k for b, k in zip(s, rk[r])]
    return bytes(s)


def aes_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """AES-CBC with PKCS7 padding."""
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad
    rk = _expand_key(key)
    out, prev = bytearray(), iv
    for i in range(0, len(data), 16):
        prev = _encrypt_block(rk, bytes(a ^ b for a, b in
                                        zip(data[i:i + 16], prev)))
        out += prev
    return bytes(out)


# ------------------------------------------------------------- RSA-OAEP

def _mgf1(seed: bytes, length: int) -> bytes:
    out = b""
    counter = 0
    while len(out) < length:
        out += hashlib.sha256(seed + counter.to_bytes(4, "big")).digest()
        counter += 1
    return out[:length]


def rsa_oaep_encrypt(modulus: int, exponent: int, message: bytes) -> bytes:
    """RSAES-OAEP with SHA-256 and MGF1-SHA-256, empty label (as the
    gateway expects - Microsoft's sample uses SHA-256 for both)."""
    k = (modulus.bit_length() + 7) // 8
    h_len = 32
    if len(message) > k - 2 * h_len - 2:
        raise ValueError("message too long for the key")
    l_hash = hashlib.sha256(b"").digest()
    ps = b"\x00" * (k - len(message) - 2 * h_len - 2)
    db = l_hash + ps + b"\x01" + message
    seed = os.urandom(h_len)
    masked_db = bytes(a ^ b for a, b in zip(db, _mgf1(seed, k - h_len - 1)))
    masked_seed = bytes(a ^ b for a, b in zip(seed, _mgf1(masked_db, h_len)))
    em = b"\x00" + masked_seed + masked_db
    c = pow(int.from_bytes(em, "big"), exponent, modulus)
    return c.to_bytes(k, "big")


# ---------------------------------------------------------- credentials

def credentials_json(username: str, password: str) -> str:
    """Credentials of a Windows / Basic connection as Power BI wants."""
    return json.dumps({"credentialData": [
        {"name": "username", "value": username},
        {"name": "password", "value": password}]})


def encrypt(plain: bytes, modulus_b64: str, exponent_b64: str) -> str:
    """Encrypt for a gateway public key (keys longer than 1024 bits)."""
    modulus_bytes = base64.b64decode(modulus_b64)
    if len(modulus_bytes) <= 128:
        raise ValueError("gateway key of 1024 bits is not supported")
    modulus = int.from_bytes(modulus_bytes, "big")
    exponent = int.from_bytes(base64.b64decode(exponent_b64), "big")
    key_enc, key_mac, iv = os.urandom(32), os.urandom(64), os.urandom(16)
    choices = bytes([0, 0])     # AES-256-CBC-PKCS7, HMAC-SHA256
    cipher = aes_cbc_encrypt(key_enc, iv, plain)
    mac = hmac.new(key_mac, choices + iv + cipher, hashlib.sha256).digest()
    message = choices + mac + iv + cipher
    keys = bytes([0, 1]) + key_enc + key_mac
    enc_keys = rsa_oaep_encrypt(modulus, exponent, keys)
    return (base64.b64encode(enc_keys).decode()
            + base64.b64encode(message).decode())

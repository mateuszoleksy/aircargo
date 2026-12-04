"""Key derivation and frame sealing.

One shared secret yields two independent values:
  * a 256-bit AES-GCM key   (never leaves the client)
  * a room id               (the only thing the relay sees)

PBKDF2-SHA256 + AES-GCM are chosen because browsers' WebCrypto supports both,
so a future GitHub Pages client can speak the exact same protocol.
"""

from __future__ import annotations

import hashlib
import json
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SALT = b"aircargo/v1"
AAD = b"aircargo/v1"
ITERATIONS = 600_000


def derive(secret: str) -> tuple[bytes, str]:
    material = hashlib.pbkdf2_hmac("sha256", secret.encode(), SALT, ITERATIONS, dklen=64)
    key = material[:32]
    room = hashlib.sha256(b"room" + material[32:]).hexdigest()[:32]
    return key, room


class Sealer:
    def __init__(self, key: bytes) -> None:
        self._aes = AESGCM(key)

    def seal(self, header: dict, data: bytes = b"") -> bytes:
        h = json.dumps(header, separators=(",", ":")).encode()
        plaintext = len(h).to_bytes(4, "big") + h + data
        nonce = os.urandom(12)
        return nonce + self._aes.encrypt(nonce, plaintext, AAD)

    def open(self, blob: bytes) -> tuple[dict, bytes]:
        """Raises cryptography.exceptions.InvalidTag on wrong key / tampering."""
        plaintext = self._aes.decrypt(blob[:12], blob[12:], AAD)
        n = int.from_bytes(plaintext[:4], "big")
        return json.loads(plaintext[4 : 4 + n]), plaintext[4 + n :]

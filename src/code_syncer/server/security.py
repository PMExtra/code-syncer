"""Password hashing, tokens and credential encryption (ADR-0007, design §12)."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return str(_hasher.hash(password))


def verify_password(password_hash: str | None, password: str) -> bool:
    if not password_hash:
        return False
    try:
        return bool(_hasher.verify(password_hash, password))
    except (VerificationError, InvalidHashError):
        return False


def generate_password() -> str:
    return secrets.token_urlsafe(18)


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class Vault:
    """AES-GCM with a versioned master key. ``aad`` binds a ciphertext to its owner row."""

    def __init__(self, keys: dict[int, bytes], current_version: int) -> None:
        self._keys = keys
        self.current_version = current_version

    def encrypt(self, plaintext: str, aad: str) -> tuple[bytes, int]:
        nonce = os.urandom(12)
        aes = AESGCM(self._keys[self.current_version])
        return nonce + aes.encrypt(nonce, plaintext.encode(), aad.encode()), self.current_version

    def decrypt(self, ciphertext: bytes, key_version: int, aad: str) -> str:
        aes = AESGCM(self._keys[key_version])
        return aes.decrypt(ciphertext[:12], ciphertext[12:], aad.encode()).decode()

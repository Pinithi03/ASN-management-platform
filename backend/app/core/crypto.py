"""
Encryption for secrets stored in the database (e.g. the SMTP password
an admin enters on the Settings page).

Uses Fernet (AES-128-CBC + HMAC-SHA256) with a key derived from SECRET_KEY,
so no extra key has to be managed. Encrypted values carry an "enc:v1:" prefix;
values without it are treated as legacy plain text and returned unchanged, so
rows saved before encryption existed keep working until they are re-saved.

Changing SECRET_KEY makes stored secrets unreadable: the admin then has to
re-enter them on the Settings page.
"""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings

_PREFIX = "enc:v1:"


def _fernet() -> Fernet:
    digest = hashlib.sha256(("ans-secret-store:" + get_settings().SECRET_KEY).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def is_encrypted(value: str | None) -> bool:
    return bool(value) and value.startswith(_PREFIX)  # type: ignore[union-attr]


def encrypt_secret(plain: str) -> str:
    """Encrypt a secret for storage. Already-encrypted values are returned as-is."""
    if is_encrypted(plain):
        return plain
    return _PREFIX + _fernet().encrypt(plain.encode()).decode()


def decrypt_secret(stored: str | None) -> str | None:
    """
    Decrypt a stored secret. Plain-text legacy values are returned unchanged.
    Returns None if the value can't be decrypted (e.g. SECRET_KEY changed).
    """
    if not stored:
        return stored
    if not is_encrypted(stored):
        return stored
    try:
        return _fernet().decrypt(stored[len(_PREFIX) :].encode()).decode()
    except InvalidToken:
        return None

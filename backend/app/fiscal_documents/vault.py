"""Sealing what an issuer keeps secret: certificates, passwords and API keys.

Sealed with a key derived from SECRET_KEY for this purpose only, opened just
before a call to the issuer, and never returned by the API or put in a backup.
Like `app.plugins.vault`, a SECRET_KEY that changed without a fallback makes
them unreadable, and the issuer then asks for them again.
"""
from __future__ import annotations

from cryptography.fernet import InvalidToken, MultiFernet

from app.core.config import get_settings
from app.core.fernet_keys import fiscal_credentials_fernet


class SealBroken(Exception):
    """It can't be opened: SECRET_KEY changed, or the data is damaged."""


def _fernet() -> MultiFernet:
    settings = get_settings()
    keys = [settings.secret_key.get_secret_value(), *settings.secret_key_fallbacks]
    return MultiFernet([fiscal_credentials_fernet(key) for key in dict.fromkeys(keys)])


def seal(value: bytes) -> str:
    return _fernet().encrypt(value).decode()


def unseal(sealed: str) -> bytes:
    try:
        return _fernet().decrypt(sealed.encode())
    except InvalidToken as exc:
        raise SealBroken from exc

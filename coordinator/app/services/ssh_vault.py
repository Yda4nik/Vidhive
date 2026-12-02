"""Symmetric encryption for optional SSH console credentials stored per agent."""

from __future__ import annotations

import base64
import hashlib
import json

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings, resolve_secret_key


_CACHE: dict[str, bytes] = {}


def _fernet() -> Fernet:
    raw = get_settings().secret_key
    digest = _CACHE.get(raw)
    if digest is None:
        secret, _ = resolve_secret_key(raw)
        digest = hashlib.sha256(secret.encode("utf-8")).digest()
        _CACHE[raw] = digest
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_ssh_secret(password: str = "", key: str = "") -> str | None:
    """Encrypt non-empty SSH credentials; returns None when both are empty."""
    if not password and not key:
        return None
    payload = json.dumps({"password": password, "key": key}).encode("utf-8")
    return _fernet().encrypt(payload).decode("ascii")


def decrypt_ssh_secret(token: str | None) -> tuple[str, str]:
    """Return (password, key), or ('', '') when missing or undecryptable."""
    if not token:
        return "", ""
    try:
        raw = _fernet().decrypt(token.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        return str(data.get("password") or ""), str(data.get("key") or "")
    except (InvalidToken, ValueError, TypeError):
        return "", ""

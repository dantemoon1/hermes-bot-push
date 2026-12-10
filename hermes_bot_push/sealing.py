"""Sealing the words, and the ids the relay tells notifications apart by.

``sealed`` is base64 of ``nonce (12 bytes) + ciphertext + tag (16 bytes)``: AES-256-GCM with the
preview key over the words as JSON in UTF-8, with ``hermes-bot-preview-v1:<sha256 of the install
key, in hex>`` as its associated data, so words sealed for one host open with no other's key.

From hermex-push (MIT, (c) 2026 Uzair Ansar): see LICENSE.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
from typing import Any, Optional

from .keys import Keys

logger = logging.getLogger("hermes_bot_push")


def associated_data(install_key: str) -> bytes:
    return b"hermes-bot-preview-v1:" + hashlib.sha256(install_key.encode()).hexdigest().encode()


def seal(words: dict[str, Any], keys: Keys, *, nonce: Optional[bytes] = None) -> Optional[str]:
    """The words sealed, or None if they could not be: never the words themselves. ``nonce`` is
    for tests; a nonce must never be used twice with a key."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = nonce or secrets.token_bytes(12)
        plain = json.dumps(words, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return base64.b64encode(nonce + AESGCM(keys.preview_key).encrypt(nonce, plain, associated_data(keys.install_key))).decode("ascii")
    except Exception as error:
        logger.warning("hermes-bot-push: words could not be sealed (%s); sending none", type(error).__name__)
        return None


def unseal(sealed: str, keys: Keys) -> dict[str, Any]:
    """What the phone does, for tests."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = base64.b64decode(sealed, validate=True)
    return json.loads(AESGCM(keys.preview_key).decrypt(raw[:12], raw[12:], associated_data(keys.install_key)))


def opaque_id(label: str, value: str, keys: Keys) -> str:
    """The same 32 hex characters for the same thing each time, telling the relay nothing of it."""
    key = hashlib.sha256(b"hermes-bot-ids-v1:" + keys.install_key.encode()).digest()
    return hmac.new(key, f"{label}:{value}".encode(), hashlib.sha256).hexdigest()[:32]

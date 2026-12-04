"""Bearer auth for the bot config API.

``BOT_API_KEYS`` is a comma-separated list of ``key-id:secret`` pairs. The secret is
compared with ``hmac.compare_digest`` and is never stored on the principal, logged,
or written to an audit row. An empty or unset list rejects every call.

When at least one bot key is configured, a bearer that matches ``CONTROL_TOKEN`` is
accepted as the key id ``legacy-control``. That alias does not open the API by
itself: with no bot keys configured, every bearer is rejected, including
``CONTROL_TOKEN``. Query-string tokens are not read here.
"""
from __future__ import annotations

import hmac
import re
import uuid
from dataclasses import dataclass

from ..config import get_secret, is_usable_secret

LEGACY_ACTOR = "legacy-control"
_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True)
class BotActor:
    """Who called. ``key_id`` is safe to audit; the secret is not on this object."""

    key_id: str
    request_id: str
    transport: str = "rest"


def configured_bot_keys() -> list[tuple[str, str]]:
    """Parsed ``(key id, secret)`` pairs. Malformed entries are skipped."""
    raw = get_secret("BOT_API_KEYS") or ""
    keys: list[tuple[str, str]] = []
    for part in raw.split(","):
        part = part.strip()
        if ":" not in part:
            continue
        key_id, secret = part.split(":", 1)
        key_id = key_id.strip()
        secret = secret.strip()
        if not key_id or not secret or not _KEY_ID.fullmatch(key_id):
            continue
        if key_id == LEGACY_ACTOR:
            continue
        keys.append((key_id, secret))
    return keys


def _eq(got: str, expected: str) -> bool:
    if len(got) != len(expected):
        return False
    return hmac.compare_digest(got, expected)


def authenticate_bearer(token: str | None) -> str | None:
    """Return the key id for a bearer secret, or None.

    The token is not logged. An unset ``BOT_API_KEYS`` returns None for every
    token, including ``CONTROL_TOKEN``.
    """
    if not token:
        return None
    keys = configured_bot_keys()
    if not keys:
        return None
    for key_id, secret in keys:
        if _eq(token, secret):
            return key_id
    expected = get_secret("CONTROL_TOKEN")
    if is_usable_secret(expected) and expected is not None and _eq(token, expected):
        return LEGACY_ACTOR
    return None


def parse_bearer_header(authorization: str | None) -> str | None:
    """The token from ``Authorization: Bearer``, or None. Other schemes are ignored."""
    if not authorization:
        return None
    scheme, _, rest = authorization.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = rest.strip()
    return token or None


def safe_request_id(header: str | None, token: str | None) -> str:
    """A request id that cannot carry a configured secret or the presented bearer."""
    secrets = [secret for _key_id, secret in configured_bot_keys()]
    control = get_secret("CONTROL_TOKEN")
    if is_usable_secret(control) and control:
        secrets.append(control)
    if token:
        secrets.append(token)
    if header:
        cleaned = header.strip()
        if (
            1 <= len(cleaned) <= 128
            and cleaned.isprintable()
            and not any(secret and secret in cleaned for secret in secrets)
        ):
            return cleaned
    return uuid.uuid4().hex

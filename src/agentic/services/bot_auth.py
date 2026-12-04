"""Bearer auth for the bot config API.

``BOT_API_KEYS`` is a comma-separated list of ``key-id:secret`` pairs. The secret is
compared with ``hmac.compare_digest`` and is never stored on the principal, logged,
or written to an audit row. An empty or unset list rejects every call.

When at least one bot key is configured, a bearer that matches ``CONTROL_TOKEN`` is
accepted on ``/api/bot`` as the key id ``legacy-control``. That alias does not open
the API by itself: with no bot keys configured, every bearer is rejected, including
``CONTROL_TOKEN``. ``/mcp`` does not accept ``CONTROL_TOKEN`` at all; use
``mcp_actor``. Query-string tokens are not read here.
"""
from __future__ import annotations

import hmac
import logging
import re
import uuid
from dataclasses import dataclass

from ..config import get_secret, is_usable_secret

log = logging.getLogger("agentic.bot_auth")

LEGACY_ACTOR = "legacy-control"
_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True)
class BotActor:
    """Who called. ``key_id`` is safe to audit; the secret is not on this object."""

    key_id: str
    request_id: str
    transport: str = "rest"


def configured_bot_keys() -> list[tuple[str, str]]:
    """Parsed ``(key id, secret)`` pairs.

    A comma separates pairs. A secret must not contain a comma. Any malformed
    segment rejects the whole value, so a broken secret cannot mint an extra
    key or leave the other keys active. A pair whose id is ``legacy-control``
    is malformed too: that id is only the ``CONTROL_TOKEN`` alias. The log line
    is a count of entries and problems, never the values. An empty value is
    "no keys", not a malformation.
    """
    raw = get_secret("BOT_API_KEYS") or ""
    if not raw.strip():
        return []
    keys: list[tuple[str, str]] = []
    problems = 0
    entries = 0
    seen: set[str] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        entries += 1
        if ":" not in part:
            problems += 1
            continue
        key_id, secret = part.split(":", 1)
        key_id = key_id.strip()
        secret = secret.strip()
        if key_id == LEGACY_ACTOR:
            # That id is only the CONTROL_TOKEN alias. A pair that claims it is malformed.
            problems += 1
            continue
        if (
            not key_id
            or not secret
            or _KEY_ID.fullmatch(key_id) is None
            or key_id in seen
        ):
            problems += 1
            continue
        seen.add(key_id)
        keys.append((key_id, secret))
    if problems:
        log.warning("BOT_API_KEYS rejected: %d entries, %d problems", entries, problems)
        return []
    return keys


def _eq(got: str, expected: str) -> bool:
    """Constant-time compare. Encoding avoids an early return on length mismatch."""
    return hmac.compare_digest(got.encode(), expected.encode())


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


def mcp_actor(authorization: str | None, request_id_header: str | None = None) -> BotActor | None:
    """Bot key for ``/mcp``.

    ``CONTROL_TOKEN`` is not accepted, even when bot keys are configured and that
    token would be ``legacy-control`` on ``/api/bot``. An empty ``BOT_API_KEYS``
    rejects every bearer. The query string is not read.
    """
    token = parse_bearer_header(authorization)
    if not token:
        return None
    for key_id, secret in configured_bot_keys():
        if _eq(token, secret):
            return BotActor(
                key_id=key_id,
                request_id=safe_request_id(request_id_header, token),
                transport="mcp",
            )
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
    """A request id that cannot carry a secret, the webhook URL, or the header value."""
    secrets = [secret for _key_id, secret in configured_bot_keys()]
    control = get_secret("CONTROL_TOKEN")
    if is_usable_secret(control) and control:
        secrets.append(control)
    for name in ("TRADE_ALERT_URL", "TRADE_ALERT_HEADER_VALUE"):
        raw = get_secret(name)
        if raw and raw.strip():
            secrets.append(raw.strip())
    if token:
        secrets.append(token)
    if header:
        cleaned = header.strip()
        folded = cleaned.casefold()
        if (
            1 <= len(cleaned) <= 128
            and cleaned.isprintable()
            and not any(secret and secret.casefold() in folded for secret in secrets)
        ):
            return cleaned
    return uuid.uuid4().hex

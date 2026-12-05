"""In-process bot scan, pause, hit, and health operations.

PR 5's MCP layer calls these functions directly. The HTTP routes under
``/api/bot`` are a thin wrapper. Nothing here places, cancels, or reads orders,
and no return value includes an account number or a webhook secret.
"""
from __future__ import annotations

import logging
import math
import re
import threading
import time
from typing import Any

from ..brokers.robinhood_mcp import orders_possible
from ..config import get_secret
from ..domain.enums import AuditEventType
from ..store.alerts import AlertStore
from ..web.health import build_health, feed_age_seconds, scanner_status
from .bot_auth import BotActor, configured_bot_keys
from .bot_config import BotConflict, BotError
from .market_hours import is_market_hours
from .scanner import ScanBusy

log = logging.getLogger("agentic.bot_scan")

MIN_SCAN_GAP_SECONDS = 300
_HIT_STATUSES = frozenset({"new", "taken", "stale", "expired"})
_MAX_HITS = 200
_EARLY_SKIP_REASONS = frozenset({
    "market_closed",
    "outside_window",
    "broker degraded",
    "broker position read failed",
})
_BANNED_KEYS = frozenset({"account_number", "account"})
_ERROR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_HIT_FIELDS = (
    "id", "kind", "underlying", "occ_symbol", "strike", "expiration",
    "contracts", "premium", "bid", "ask", "status", "delivery_status",
    "late", "partial", "created_at",
)


class BotNotFound(BotError):
    """The row does not exist."""


class BotRateLimited(BotError):
    """A bot scan was requested again before the minimum gap elapsed."""

    def __init__(self, retry_after: int, message: str = "scan requested too soon"):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class BotFailure(Exception):
    """The scan failed. The message is safe to return."""


class _BotScanGate:
    """Per-app lock for bot-requested scans. The background loop does not use it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = False
        self.last_started: float | None = None


def _gate(deps: Any) -> _BotScanGate:
    gate = getattr(deps, "bot_scan_gate", None)
    if gate is None:
        gate = _BotScanGate()
        deps.bot_scan_gate = gate
    return gate


def _public(obj: Any) -> Any:
    """Drop account-number fields. Bot responses never return them."""
    if isinstance(obj, dict):
        return {
            str(key): _public(value)
            for key, value in obj.items()
            if str(key).casefold() not in _BANNED_KEYS
        }
    if isinstance(obj, list):
        return [_public(value) for value in obj]
    return obj


def _redact_text(text: str, secrets: list[str]) -> str:
    updated = text
    for secret in secrets:
        if not secret:
            continue
        needle = secret.casefold()
        folded = updated.casefold()
        if needle not in folded:
            continue
        pieces: list[str] = []
        start = 0
        while True:
            found = folded.find(needle, start)
            if found < 0:
                pieces.append(updated[start:])
                break
            pieces.append(updated[start:found])
            pieces.append("[redacted]")
            start = found + len(needle)
        updated = "".join(pieces)
    return updated


def _webhook_secrets() -> list[str]:
    found: list[str] = []
    for name in ("TRADE_ALERT_URL", "TRADE_ALERT_HEADER_VALUE"):
        raw = get_secret(name)
        if raw and raw.strip():
            found.append(raw.strip())
    for _key_id, secret in configured_bot_keys():
        if secret:
            found.append(secret)
    return sorted(set(found), key=len, reverse=True)


def _redact_webhook(obj: Any) -> Any:
    secrets = _webhook_secrets()
    if isinstance(obj, str):
        return _redact_text(obj, secrets)
    if isinstance(obj, dict):
        return {key: _redact_webhook(value) for key, value in obj.items()}
    if isinstance(obj, list):
        return [_redact_webhook(value) for value in obj]
    return obj


def _optional_reason(body: Any, *, default: str | None) -> str | None:
    if body is None:
        return default
    if not isinstance(body, dict):
        raise BotError("Request body must be an object.")
    unknown = sorted(set(body) - {"reason"})
    if unknown:
        raise BotError(f"Unknown keys: {', '.join(unknown)}.")
    if "reason" not in body or body["reason"] is None:
        return default
    reason = body["reason"]
    if not isinstance(reason, str):
        raise BotError("reason must be a string.")
    reason = reason.strip()
    if not reason:
        return default
    if len(reason) > 200 or not reason.isprintable():
        raise BotError("reason must be printable text of at most 200 characters.")
    return reason


def _force_flag(body: Any) -> bool:
    if body is None:
        return False
    if not isinstance(body, dict):
        raise BotError("Request body must be an object.")
    unknown = sorted(set(body) - {"force"})
    if unknown:
        raise BotError(f"Unknown keys: {', '.join(unknown)}.")
    if "force" not in body or body["force"] is None:
        return False
    if not isinstance(body["force"], bool):
        raise BotError("force must be true or false.")
    return body["force"]


def _bounded_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise BotError("limit must be a whole number.")
    if limit < 1:
        raise BotError("limit must be at least 1.")
    return min(limit, _MAX_HITS)


def _bot_source(actor: BotActor) -> str:
    return f"bot:{actor.key_id}"


def _bot_audit(actor: BotActor) -> dict[str, str]:
    """Source plus the key id and transport for a bot pause or resume row."""
    return {"source": _bot_source(actor), "actor": actor.key_id, "transport": actor.transport}


def _pause_source(killswitch: Any) -> str | None:
    """Who engaged the current pause. Unreadable rows are not bot-owned."""
    if not killswitch.is_paused():
        return None
    try:
        source = killswitch.pause_source()
    except Exception as exc:  # noqa: BLE001 — a bad audit row must not become a 500
        log.warning("Pause source could not be read (%s).", type(exc).__name__)
        return None
    return source if isinstance(source, str) else None


def _owned_by_bot(source: str | None) -> bool:
    return isinstance(source, str) and source.startswith("bot:") and len(source) > len("bot:")


def _is_safety_reason(reason: str | None) -> bool:
    text = (reason or "").casefold()
    return text.startswith("auto-trip") or "degraded" in text or "safety" in text


def _resume_refusal(reason: str | None) -> str:
    if _is_safety_reason(reason):
        return "pause owned by safety; needs Mario"
    return "pause owned by owner; needs Mario"


def _alert_store(deps: Any) -> AlertStore | None:
    scanner = getattr(deps, "scanner", None)
    store = getattr(scanner, "alerts", None) if scanner is not None else None
    if store is not None:
        return store
    killswitch = getattr(deps, "killswitch", None)
    db = getattr(killswitch, "db", None) if killswitch is not None else None
    if db is None:
        return None
    return AlertStore(db)


def _hit(row: dict[str, Any]) -> dict[str, Any]:
    shaped = {key: row.get(key) for key in _HIT_FIELDS}
    shaped["late"] = bool(row.get("late"))
    shaped["partial"] = bool(row.get("partial"))
    return shaped


def _public_skips(skips: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in skips or []:
        if not isinstance(item, dict):
            continue
        out.append({"symbol": item.get("symbol"), "reason": item.get("reason")})
    return out


def _audit_scan(deps: Any, actor: BotActor, force: bool, status: str) -> None:
    audit = getattr(deps, "audit", None)
    if audit is None:
        return
    audit.record(
        AuditEventType.SCAN_REQUEST,
        {
            "actor": actor.key_id,
            "transport": actor.transport,
            "force": bool(force),
            "status": status,
            "request_id": actor.request_id,
        },
        source=_bot_source(actor),
    )
    log.info("bot scan actor=%s force=%s status=%s", actor.key_id, bool(force), status)


def _audit_scan_best_effort(deps: Any, actor: BotActor, force: bool, status: str) -> None:
    """Write the audit row, then let the caller return 409 or 429 anyway."""
    try:
        _audit_scan(deps, actor, force, status)
    except Exception as exc:  # noqa: BLE001 — the HTTP status is the caller's
        log.warning("bot scan audit failed (%s)", type(exc).__name__)


def _retry_after(gate: _BotScanGate) -> int | None:
    if gate.last_started is None:
        return None
    remaining = MIN_SCAN_GAP_SECONDS - (time.monotonic() - gate.last_started)
    if remaining <= 0:
        return None
    return max(1, math.ceil(remaining))


def pause_scanner(deps: Any, body: Any, actor: BotActor) -> dict[str, Any]:
    """Engage the kill switch. A pause a bot did not make is left as it is.

    Inserts stay pending: the scanner still runs, and ``_emit_play`` does not post.
    """
    reason = _optional_reason(body, default="bot") or "bot"
    if _is_safety_reason(reason):
        raise BotError("pause reason is reserved for safety")
    killswitch = deps.killswitch
    if killswitch.is_paused():
        if _owned_by_bot(_pause_source(killswitch)) and killswitch.reason() != reason:
            killswitch.pause(reason, **_bot_audit(actor))
        return {"paused": True, "reason": killswitch.reason()}
    killswitch.pause(reason, **_bot_audit(actor))
    return {"paused": True, "reason": killswitch.reason()}


def resume_scanner(deps: Any, body: Any, actor: BotActor) -> dict[str, Any]:
    """Release a pause a bot key made. Owner and safety pauses return 409."""
    reason = _optional_reason(body, default=None)
    killswitch = deps.killswitch
    if not killswitch.is_paused():
        return {"paused": False, "reason": reason or killswitch.reason()}
    if not _owned_by_bot(_pause_source(killswitch)):
        raise BotConflict(_resume_refusal(killswitch.reason()))
    killswitch.resume(reason or "bot", **_bot_audit(actor))
    return {"paused": False, "reason": killswitch.reason()}


def _result_from_run(scanner: Any, inserted: int, row: dict[str, Any] | None, *, enabled: bool) -> dict[str, Any]:
    if row is None:
        return {
            "status": "skipped",
            "reason": "disabled" if not enabled else "scanner unavailable",
            "alerts_inserted": 0,
            "alerts_sent": 0,
            "skips": [],
            "scanned_at": None,
        }
    status = row.get("status") if row.get("status") in ("ok", "skipped") else "skipped"
    reason = row.get("reason")
    if status != "ok" and reason in _EARLY_SKIP_REASONS:
        skips: list[dict[str, Any]] = []
    else:
        skips = _public_skips(getattr(scanner, "last_skips", []))
    return {
        "status": status,
        "reason": reason,
        "alerts_inserted": int(inserted) if status == "ok" else 0,
        "alerts_sent": int(row.get("alerts_sent") or 0),
        "skips": skips,
        "scanned_at": row.get("scanned_at"),
    }


async def run_scan(deps: Any, body: Any, actor: BotActor) -> dict[str, Any]:
    """Run one scan. Default honors the session clock. ``force`` still only reads.

    One bot scan at a time (409). Another bot scan inside 300 seconds is 429.
    Webhooks send only when the kill switch is off; a pause leaves rows pending.
    """
    force = _force_flag(body)
    scanner = getattr(deps, "scanner", None)
    if scanner is None or not hasattr(scanner, "run_once"):
        raise BotError("No scanner is configured.")
    gate = _gate(deps)
    with gate.lock:
        if gate.running or bool(getattr(scanner, "_scan_active", False)):
            _audit_scan_best_effort(deps, actor, force, "conflict")
            raise BotConflict("scan already running")
        retry = _retry_after(gate)
        if retry is not None:
            _audit_scan_best_effort(deps, actor, force, "rate_limited")
            raise BotRateLimited(retry)
        gate.running = True
    try:
        store = getattr(scanner, "alerts", None)
        before = len(store.runs()) if store is not None else 0
        try:
            inserted = await scanner.run_once(force=force)
        except ScanBusy:
            _audit_scan_best_effort(deps, actor, force, "conflict")
            raise BotConflict("scan already running") from None
        except (BotError, BotConflict, BotFailure):
            raise
        except Exception as exc:
            log.warning("bot scan failed (%s)", type(exc).__name__)
            gate.last_started = time.monotonic()
            _audit_scan_best_effort(deps, actor, force, "error")
            raise BotFailure("scan failed") from None
        after = store.runs() if store is not None else []
        row = after[-1] if len(after) > before else None
        body_out = _result_from_run(
            scanner, inserted, row, enabled=bool(deps.settings.entry.enabled),
        )
        # The gap starts when the scan returns, even if the audit write fails.
        gate.last_started = time.monotonic()
        _audit_scan(deps, actor, force, str(body_out["status"]))
        return _public(body_out)
    finally:
        with gate.lock:
            gate.running = False


def _public_last_error(value: Any) -> str | None:
    """Exception class name only. A message can carry account or webhook text."""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if _ERROR_NAME.fullmatch(name):
        return name
    return None


def get_scan_status(deps: Any) -> dict[str, Any]:
    """Merge of ``GET /api/scan-status`` and the ``/health`` scanner block."""
    snap = scanner_status(deps)
    scanner = getattr(deps, "scanner", None)
    paused = bool(deps.killswitch.is_paused())
    possible = orders_possible()
    return _public({
        "enabled": bool(deps.settings.entry.enabled),
        "paused": paused,
        "pause_reason": deps.killswitch.reason() if paused else None,
        "market_open": is_market_hours(),
        "last_scan_at": snap.get("last_scan_at"),
        "last_status": snap.get("last_status"),
        "age_seconds": snap.get("age_seconds"),
        "window_seconds": snap.get("window_seconds"),
        "watchlist_count": len(deps.settings.entry.watchlist or []),
        "last_error": _public_last_error(
            getattr(scanner, "last_error", None) if scanner is not None else None
        ),
        "last_skips": list(getattr(scanner, "last_skips", []) or []) if scanner is not None else [],
        "feed_age_seconds": feed_age_seconds(scanner) if scanner is not None else None,
        "orders_hard_disabled": not possible,
        "orders_possible": possible,
    })


def list_hits(deps: Any, *, status: str | None, limit: int) -> dict[str, Any]:
    if status is not None and status not in _HIT_STATUSES:
        raise BotError("status must be new, taken, stale, or expired.")
    capped = _bounded_limit(limit)
    store = _alert_store(deps)
    rows = store.hits(status=status, limit=capped) if store is not None else []
    return _public({"hits": [_hit(row) for row in rows]})


def get_hit(deps: Any, alert_id: str) -> dict[str, Any]:
    store = _alert_store(deps)
    row = store.hit(alert_id) if store is not None else None
    if row is None:
        raise BotNotFound("hit not found")
    return _public(_hit(row))


async def test_webhook(deps: Any) -> dict[str, Any]:
    """Send one test webhook. The response never includes the URL or header value."""
    from ..notify.trade_alerts import alerts_from_deps

    alerts = alerts_from_deps(deps)
    result = await alerts.send_test()
    status = alerts.status()
    body: dict[str, Any] = {
        "ok": bool(result.get("ok")),
        "alerts": {
            "mode": status.get("mode"),
            "webhook_configured": bool(status.get("webhook_configured")),
            "last_sent_at": status.get("last_sent_at"),
            "last_status": status.get("last_status"),
        },
    }
    if not result.get("ok"):
        raw = result.get("error") or "webhook test failed"
        body["error"] = _redact_text(str(raw), _webhook_secrets())
    return _public(_redact_webhook(body))


def get_health(deps: Any) -> dict[str, Any]:
    """Same body as ``GET /health``. That route stays unauthenticated for Render."""
    return _public(build_health(deps))

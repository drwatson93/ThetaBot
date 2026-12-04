"""In-process bot config service.

PR 5's MCP layer calls these functions directly. The HTTP routes under
``/api/bot`` are a thin wrapper. The overlay file stays the only copy of
runtime edits — criteria are not stored in SQLite.

The service never places, cancels, or reads orders, and it never returns the
Robinhood account number. Locked runtime paths (broker, market data, robinhood,
web) are not writable. One scope, ``scanner``, covers every function here.
"""
from __future__ import annotations

import json
import logging
import math
import re
from typing import Any

from pydantic import ValidationError

from ..config import (
    Settings, _deep_merge, load_config, load_overlay, save_overlay, strip_locked_overlay,
)
from ..domain.enums import AuditEventType
from ..entry.setups import ALL_LABELS, CANDIDATE
from .bot_auth import BotActor

log = logging.getLogger("agentic.bot_config")

MAX_WATCHLIST = 40
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.]{0,5}$")
RULE_CATALOG = ("profit-target", "stop-loss", "tv-signal")
_SETUP_LABELS = frozenset(ALL_LABELS) | frozenset(CANDIDATE)
_AUDIT_TYPES = ("CONFIG_EDIT", "KILLSWITCH", "SCAN_REQUEST")

# kind, lo, hi, nullable. Shipped defaults and config.example.yaml / config.render.example.yaml
# sit inside these ranges (see tests/test_bot_config.py). Widen a bound before rejecting a
# value the process already runs with; do not change the stored setting.
_CRITERIA_BOUNDS: dict[str, tuple[str, float, float, bool]] = {
    "delta_min": ("float", 0.05, 0.45, False),
    "delta_max": ("float", 0.05, 0.45, False),
    "dte_min": ("int", 1, 45, False),
    "dte_max": ("int", 1, 45, False),
    "min_annualized_yield": ("float", 0.0, 2.0, False),
    "min_open_interest": ("int", 0, 100_000, False),
    "min_volume": ("int", 0, 100_000, False),
    "max_spread_pct": ("float", 0.01, 0.50, False),
    "exclude_earnings_days": ("int", 0, 30, False),
    "min_iv_rv_ratio": ("float", 1.0, 3.0, True),
    "min_iv_rank": ("float", 0, 100, True),
    "min_quality_score": ("float", 0, 100, True),
    "min_adx": ("float", 0, 100, True),
    "rsi_min": ("float", 0, 100, True),
    "rsi_max": ("float", 0, 100, True),
    "min_bb_percent_b": ("float", -0.5, 1.5, True),
    "max_pct_below_sma200": ("float", 0.0, 0.50, True),
    "min_strike_expected_moves": ("float", 0.0, 3.0, True),
    "support_buffer_pct": ("float", 0.0, 0.20, False),
    "cc_below_basis_after_days": ("int", 1, 365, True),
}
_SIZING_BOUNDS: dict[str, tuple[str, float, float, bool]] = {
    "max_position_size_pct": ("float", 0.02, 0.25, False),
    "max_concurrent_positions": ("int", 1, 20, False),
    "max_concurrent_cc": ("int", 0, 20, False),
    "total_bp_utilization_target": ("float", 0.10, 0.80, False),
    "buying_power_reserve_pct": ("float", 0.0, 0.50, False),
    "max_pct_per_underlying": ("float", 0.05, 0.40, True),
    "target_positions": ("int", 1, 30, True),
    "max_pct_of_oi": ("float", 0.01, 0.25, True),
}
CRITERIA_FIELDS = frozenset(_CRITERIA_BOUNDS) | frozenset({
    "cc_otm_band", "avoid_setups", "require_setups",
})
SIZING_FIELDS = frozenset(_SIZING_BOUNDS)
_UPDATE_KEYS = frozenset({
    "criteria", "cc_criteria", "sizing", "earnings_gate",
    "scan_interval_seconds", "enabled", "macro", "risk", "trading_start",
})
_MACRO_KEYS = frozenset({"hard_gate", "skip_confirmed_downtrend"})
_RISK_KEYS = frozenset({"max_pct_per_sector"})
_RULE_BODY = frozenset({"name", "enabled", "params", "rules_base", "requires_approval"})


class BotError(ValueError):
    """The change is rejected. The message is safe to return to the caller."""


class BotConflict(BotError):
    """The rules list changed since ``rules_base`` was read. Nothing was written."""


def _scrub(obj: Any) -> Any:
    """Drop ``account_number`` keys. Bot responses never return that field."""
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items() if k != "account_number"}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def _number(path: str, value: Any, spec: tuple[str, float, float, bool]) -> Any:
    kind, lo, hi, nullable = spec
    if value is None:
        if nullable:
            return None
        raise BotError(f"{path} is required.")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BotError(f"{path} must be a number.")
    if isinstance(value, float) and not math.isfinite(value):
        raise BotError(f"{path} must be a finite number.")
    if kind == "int" and not isinstance(value, int):
        raise BotError(f"{path} must be a whole number from {int(lo)} to {int(hi)}.")
    if not (lo <= value <= hi):
        if kind == "int":
            raise BotError(f"{path} must be a whole number from {int(lo)} to {int(hi)}.")
        raise BotError(f"{path} must be between {lo} and {hi}.")
    return value


def _bool(path: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise BotError(f"{path} must be true or false.")
    return value


def _setups(path: str, value: Any) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise BotError(f"{path} must be null or a list of setup labels.")
    bad = [item for item in value if item not in _SETUP_LABELS]
    if bad:
        raise BotError(f"Unknown setup label(s): {', '.join(bad)}.")
    return list(value)


def _band(path: str, value: Any) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise BotError(f"{path} must be two numbers from 0 to 0.50.")
    nums: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise BotError(f"{path} must be two numbers from 0 to 0.50.")
        if isinstance(item, float) and not math.isfinite(item):
            raise BotError(f"{path} must be two numbers from 0 to 0.50.")
        if not (0 <= float(item) <= 0.50):
            raise BotError(f"{path} must be two numbers from 0 to 0.50.")
        nums.append(float(item) if isinstance(item, float) else item)
    if float(nums[0]) > float(nums[1]):
        raise BotError(f"{path} low must be <= high.")
    return nums


def _normalize_criteria_field(key: str, value: Any, prefix: str) -> Any:
    path = f"{prefix}.{key}"
    if key in _CRITERIA_BOUNDS:
        return _number(path, value, _CRITERIA_BOUNDS[key])
    if key == "cc_otm_band":
        return _band(path, value)
    if key in {"avoid_setups", "require_setups"}:
        return _setups(path, value)
    raise BotError(f"Unknown keys: {path}.")


def _check_pairs(prospective: dict, raw: dict, label: str) -> None:
    if "delta_min" in raw or "delta_max" in raw:
        if prospective["delta_min"] > prospective["delta_max"]:
            raise BotError(f"{label}.delta_min must be <= delta_max.")
    if "dte_min" in raw or "dte_max" in raw:
        if prospective["dte_min"] > prospective["dte_max"]:
            raise BotError(f"{label}.dte_min must be <= dte_max.")
    if "rsi_min" in raw or "rsi_max" in raw:
        lo, hi = prospective.get("rsi_min"), prospective.get("rsi_max")
        if lo is not None and hi is not None and lo > hi:
            raise BotError(f"{label}.rsi_min must be <= rsi_max.")


def _criteria_block(current: Any, raw: Any, label: str) -> dict:
    if not isinstance(raw, dict) or not raw:
        raise BotError(f"{label} must be a non-empty object.")
    unknown = sorted(set(raw) - CRITERIA_FIELDS)
    if unknown:
        raise BotError(f"Unknown keys: {', '.join(f'{label}.{k}' for k in unknown)}.")
    out = {key: _normalize_criteria_field(key, raw[key], label) for key in raw}
    prospective = current.model_dump()
    prospective.update(out)
    _check_pairs(prospective, raw, label)
    return out


def _sizing_block(raw: Any) -> dict:
    if not isinstance(raw, dict) or not raw:
        raise BotError("sizing must be a non-empty object.")
    unknown = sorted(set(raw) - SIZING_FIELDS)
    if unknown:
        raise BotError(f"Unknown keys: {', '.join(f'sizing.{k}' for k in unknown)}.")
    return {key: _number(f"sizing.{key}", raw[key], _SIZING_BOUNDS[key]) for key in raw}


def _trading_start(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}", value):
        raise BotError("trading_start must be HH:MM from 09:45 to 15:30 America/New_York.")
    hour, minute = int(value[:2]), int(value[3:])
    if hour > 23 or minute > 59:
        raise BotError("trading_start must be HH:MM from 09:45 to 15:30 America/New_York.")
    clock = hour * 60 + minute
    if not (9 * 60 + 45 <= clock <= 15 * 60 + 30):
        raise BotError("trading_start must be HH:MM from 09:45 to 15:30 America/New_York.")
    return value


def validate_criteria_update(settings: Settings, body: Any) -> dict:
    """Return a settings patch, or raise ``BotError``. Does not write."""
    if not isinstance(body, dict) or not body:
        raise BotError("Request body must be a non-empty object.")
    unknown = sorted(set(body) - _UPDATE_KEYS)
    if unknown:
        raise BotError(f"Unknown keys: {', '.join(unknown)}.")
    entry: dict[str, Any] = {}
    if "criteria" in body:
        entry["criteria"] = _criteria_block(settings.entry.criteria, body["criteria"], "criteria")
    if "cc_criteria" in body:
        entry["cc_criteria"] = _criteria_block(
            settings.entry.cc_criteria, body["cc_criteria"], "cc_criteria"
        )
    if "sizing" in body:
        entry["sizing"] = _sizing_block(body["sizing"])
    if "earnings_gate" in body:
        entry["earnings_gate"] = _bool("earnings_gate", body["earnings_gate"])
    if "scan_interval_seconds" in body:
        entry["scan_interval_seconds"] = _number(
            "scan_interval_seconds", body["scan_interval_seconds"], ("int", 300, 3600, False)
        )
    if "enabled" in body:
        entry["enabled"] = _bool("enabled", body["enabled"])
    patch: dict[str, Any] = {}
    if entry:
        patch["entry"] = entry
    if "macro" in body:
        raw = body["macro"]
        if not isinstance(raw, dict) or not raw:
            raise BotError("macro must be a non-empty object.")
        extra = sorted(set(raw) - _MACRO_KEYS)
        if extra:
            raise BotError(f"Unknown keys: {', '.join(f'macro.{k}' for k in extra)}.")
        patch["macro"] = {key: _bool(f"macro.{key}", raw[key]) for key in raw}
    if "risk" in body:
        raw = body["risk"]
        if not isinstance(raw, dict) or not raw:
            raise BotError("risk must be a non-empty object.")
        extra = sorted(set(raw) - _RISK_KEYS)
        if extra:
            raise BotError(f"Unknown keys: {', '.join(f'risk.{k}' for k in extra)}.")
        patch["risk"] = {
            "max_pct_per_sector": _number(
                "risk.max_pct_per_sector", raw["max_pct_per_sector"], ("float", 0.10, 0.60, True)
            )
        } if "max_pct_per_sector" in raw else {}
        if not patch["risk"]:
            raise BotError("risk must be a non-empty object.")
    if "trading_start" in body:
        patch["trading_start"] = _trading_start(body["trading_start"])
    if not patch:
        raise BotError("Request body must be a non-empty object.")
    return patch


def assert_current_values_fit(settings: Settings) -> None:
    """Raise ``BotError`` when a value the process already holds is outside a bot bound."""
    criteria = {key: getattr(settings.entry.criteria, key) for key in CRITERIA_FIELDS}
    cc = {key: getattr(settings.entry.cc_criteria, key) for key in CRITERIA_FIELDS}
    sizing = {key: getattr(settings.entry.sizing, key) for key in SIZING_FIELDS}
    validate_criteria_update(settings, {
        "criteria": criteria,
        "cc_criteria": cc,
        "sizing": sizing,
        "earnings_gate": settings.entry.earnings_gate,
        "scan_interval_seconds": settings.entry.scan_interval_seconds,
        "enabled": settings.entry.enabled,
        "macro": {
            "hard_gate": settings.macro.hard_gate,
            "skip_confirmed_downtrend": settings.macro.skip_confirmed_downtrend,
        },
        "risk": {"max_pct_per_sector": settings.risk.max_pct_per_sector},
        "trading_start": settings.trading_start,
    })


def _parse_tickers(raw: Any) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise BotError("tickers must be a non-empty list.")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise BotError("tickers must be strings.")
        symbol = item.strip().upper()
        if not TICKER_RE.fullmatch(symbol):
            raise BotError(f"Invalid ticker: {symbol!r}.")
        if symbol not in seen:
            out.append(symbol)
            seen.add(symbol)
    return out


def _parse_overrides(raw: Any, allowed: set[str]) -> dict[str, dict]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise BotError("per_ticker must be an object.")
    out: dict[str, dict] = {}
    for key, fields in raw.items():
        if not isinstance(key, str):
            raise BotError("per_ticker keys must be tickers.")
        symbol = key.strip().upper()
        if symbol not in allowed:
            raise BotError(f"Unknown ticker in per_ticker: {symbol!r}.")
        if not isinstance(fields, dict):
            raise BotError(f"per_ticker.{symbol} must be an object.")
        unknown = sorted(set(fields) - CRITERIA_FIELDS)
        if unknown:
            raise BotError(
                f"Unknown keys: {', '.join(f'per_ticker.{symbol}.{k}' for k in unknown)}."
            )
        normalized = {k: _normalize_criteria_field(k, fields[k], f"per_ticker.{symbol}") for k in fields}
        out[symbol] = normalized
    return out


def list_watchlist(settings: Settings) -> dict:
    tickers = list(settings.entry.watchlist or [])
    per = {
        str(key): dict(val)
        for key, val in (settings.entry.per_ticker or {}).items()
        if isinstance(val, dict)
    }
    return _scrub({
        "tickers": tickers,
        "per_ticker": per,
        "tiers": dict(settings.entry.watchlist_tiers or {}),
        "count": len(tickers),
    })


def _pop_symbol(mapping: dict, symbol: str) -> None:
    for key in list(mapping):
        if str(key).upper() == symbol:
            mapping.pop(key, None)


def _read_base_config():
    try:
        return load_config(apply_overlay=False)
    except Exception as exc:  # noqa: BLE001 — a missing base file must not block an edit
        log.warning("Base config was not read while editing per_ticker (%s).", type(exc).__name__)
        return None


def _base_per_ticker_keys() -> set[str]:
    base = _read_base_config()
    if base is None:
        return set()
    return {str(key).upper() for key in (base.entry.per_ticker or {})}


def _base_per_ticker_entry(symbol: str) -> dict | None:
    """Base-file per-ticker overrides for ``symbol``, matched without case."""
    base = _read_base_config()
    if base is None:
        return None
    for key, val in (base.entry.per_ticker or {}).items():
        if str(key).upper() == symbol.upper() and isinstance(val, dict):
            return dict(val)
    return None


def _load_overlay_dict() -> dict:
    overlay = load_overlay()
    return overlay if isinstance(overlay, dict) else {}


def _clear_null_tombstone(mapping: dict, symbol: str) -> None:
    """Drop a null per-ticker tombstone for ``symbol``, ignoring case."""
    for key in list(mapping):
        if str(key).upper() == symbol.upper() and mapping[key] is None:
            mapping.pop(key, None)


def _overlay_slot(mapping: dict, symbol: str) -> dict:
    """The symbol's override dict. A null tombstone is removed, not merged."""
    found = None
    for key in list(mapping):
        if str(key).upper() == symbol.upper():
            found = key
            break
    slot = mapping.pop(found) if found is not None else None
    if not isinstance(slot, dict):
        slot = {}
    return slot


def _write_watchlist_overlay(
    settings: Settings,
    *,
    overrides: dict[str, dict] | None = None,
    removed: set[str] | None = None,
    added: set[str] | None = None,
) -> None:
    """Replace the watchlist list. Delete removed per-ticker keys; tombstone base-file keys.

    Re-adding a symbol clears its null tombstone so the base-file overrides apply again.
    """
    overlay = _load_overlay_dict()
    entry = overlay.get("entry")
    if not isinstance(entry, dict):
        entry = {}
        overlay["entry"] = entry
    entry["watchlist"] = list(settings.entry.watchlist or [])
    per = entry.get("per_ticker")
    if not isinstance(per, dict):
        per = {}
    for symbol in added or ():
        _clear_null_tombstone(per, symbol)
    for symbol, fields in (overrides or {}).items():
        slot = _overlay_slot(per, symbol)
        slot.update(fields)
        per[symbol] = slot
    base_keys = _base_per_ticker_keys() if removed else set()
    for symbol in removed or ():
        _pop_symbol(per, symbol)
        if symbol in base_keys:
            per[symbol] = None
    if per:
        entry["per_ticker"] = per
    else:
        entry.pop("per_ticker", None)
    save_overlay(overlay)


def _leaf_diff(before: Any, after: Any):
    from ..web.settings import _leaf_diff as leaf_diff
    return leaf_diff(before, after)


def _record(audit: Any, actor: BotActor, tool: str, values: dict) -> None:
    if audit is None or not values:
        return
    audit.record(
        AuditEventType.CONFIG_EDIT,
        {
            "actor": actor.key_id,
            "transport": actor.transport,
            "tool": tool,
            "request_id": actor.request_id,
            "values": values,
        },
        source=f"bot:{actor.key_id}",
    )
    log.info("Bot config edit tool=%s actor=%s", tool, actor.key_id)


def _mutate_and_diff(settings: Settings, apply) -> dict:
    before = settings.model_dump(mode="json")
    apply()
    return _leaf_diff(before, settings.model_dump(mode="json"))


def add_tickers(settings: Settings, body: Any, actor: BotActor, audit: Any) -> dict:
    if not isinstance(body, dict):
        raise BotError("Request body must be an object.")
    unknown = sorted(set(body) - {"tickers", "per_ticker"})
    if unknown:
        raise BotError(f"Unknown keys: {', '.join(unknown)}.")
    tickers = _parse_tickers(body.get("tickers"))
    overrides = _parse_overrides(body.get("per_ticker"), set(tickers))
    # The override is merged onto both CSP and covered-call criteria, so min <= max
    # has to hold for both.
    for symbol, fields in overrides.items():
        for base in (settings.entry.criteria, settings.entry.cc_criteria):
            current = settings.entry.criteria_for(symbol, base)
            _criteria_block(current, fields, f"per_ticker.{symbol}")
    current = list(settings.entry.watchlist or [])
    seen = {str(item).upper() for item in current}
    for symbol in tickers:
        if symbol not in seen:
            current.append(symbol)
            seen.add(symbol)
    if len(current) > MAX_WATCHLIST:
        raise BotError(f"Watchlist cannot exceed {MAX_WATCHLIST} names.")

    def apply() -> None:
        settings.entry.watchlist = current
        live = settings.entry.per_ticker
        for symbol in tickers:
            if symbol in overrides:
                continue
            if any(
                str(key).upper() == symbol and isinstance(live.get(key), dict)
                for key in list(live)
            ):
                continue
            copied = _base_per_ticker_entry(symbol)
            if copied is None:
                continue
            _pop_symbol(live, symbol)
            live[symbol] = copied
        for symbol, fields in overrides.items():
            slot = live.get(symbol)
            slot = dict(slot) if isinstance(slot, dict) else {}
            slot.update(fields)
            live[symbol] = slot

    values = _mutate_and_diff(settings, apply)
    if values:
        _write_watchlist_overlay(settings, overrides=overrides, added=set(tickers))
        _record(audit, actor, "add_tickers", values)
    return list_watchlist(settings)


def remove_tickers(settings: Settings, body: Any, actor: BotActor, audit: Any) -> dict:
    if not isinstance(body, dict):
        raise BotError("Request body must be an object.")
    unknown = sorted(set(body) - {"tickers"})
    if unknown:
        raise BotError(f"Unknown keys: {', '.join(unknown)}.")
    tickers = _parse_tickers(body.get("tickers"))
    removing = set(tickers)
    kept = [item for item in list(settings.entry.watchlist or []) if str(item).upper() not in removing]

    def apply() -> None:
        settings.entry.watchlist = kept
        live = settings.entry.per_ticker
        for symbol in removing:
            _pop_symbol(live, symbol)

    values = _mutate_and_diff(settings, apply)
    if values:
        _write_watchlist_overlay(settings, removed=removing)
        _record(audit, actor, "remove_tickers", values)
    return list_watchlist(settings)


def get_criteria(settings: Settings, scope: str = "both") -> dict:
    if scope not in {"csp", "cc", "both"}:
        raise BotError("scope must be csp, cc, or both.")
    from ..web.settings import overlay_source_paths

    body: dict[str, Any] = {
        "scope": scope,
        "sizing": settings.entry.sizing.model_dump(mode="json"),
        "earnings_gate": settings.entry.earnings_gate,
        "scan_interval_seconds": settings.entry.scan_interval_seconds,
        "enabled": settings.entry.enabled,
        "macro": settings.macro.model_dump(mode="json"),
        "risk": settings.risk.model_dump(mode="json"),
        "trading_start": settings.trading_start,
        "from_overlay": overlay_source_paths(),
    }
    if scope in {"csp", "both"}:
        body["criteria"] = settings.entry.criteria.model_dump(mode="json")
    if scope in {"cc", "both"}:
        body["cc_criteria"] = settings.entry.cc_criteria.model_dump(mode="json")
    return _scrub(body)


def _reject_locked(patch: dict) -> None:
    from ..web.settings import SettingsEditError, _reject_protected

    try:
        _reject_protected(patch)
    except SettingsEditError as exc:
        raise BotError(str(exc)) from exc


def _apply_patch(settings: Settings, patch: dict) -> None:
    from ..web.settings import _apply_in_place

    _reject_locked(patch)
    merged = _deep_merge(settings.model_dump(), patch)
    try:
        validated = Settings.model_validate(merged)
    except ValidationError as exc:
        locs = [".".join(str(part) for part in err.get("loc", ())) for err in exc.errors()]
        raise BotError("Invalid setting value(s): " + ", ".join(locs)) from exc
    _apply_in_place(settings, validated, patch)


def _save_patch(patch: dict) -> None:
    overlay = _deep_merge(_load_overlay_dict(), patch)
    overlay, stripped = strip_locked_overlay(overlay)
    if stripped:
        log.warning("Dropped locked overlay keys on save: %s", ", ".join(stripped))
    save_overlay(overlay)


def update_criteria(settings: Settings, body: Any, actor: BotActor, audit: Any) -> dict:
    patch = validate_criteria_update(settings, body)
    before = settings.model_dump(mode="json")
    _apply_patch(settings, patch)
    values = _leaf_diff(before, settings.model_dump(mode="json"))
    if values:
        _save_patch(patch)
        _record(audit, actor, "update_criteria", values)
    return {"ok": True, "changed": sorted(values), "values": _scrub(values)}


def list_rules(settings: Settings) -> dict:
    from ..web.settings import rules_signature

    return _scrub({
        "rules": [rule.model_dump(mode="json") for rule in settings.rules],
        "rules_signature": rules_signature(settings.rules),
        "catalog": list(RULE_CATALOG),
    })


def update_rule(settings: Settings, body: Any, actor: BotActor, audit: Any) -> dict:
    from ..web.settings import (
        RulesConflict, SettingsEditError, prepare_rules_update, rules_signature,
    )

    if not isinstance(body, dict):
        raise BotError("Request body must be an object.")
    unknown = sorted(set(body) - _RULE_BODY)
    if unknown:
        raise BotError(f"Unknown keys: {', '.join(unknown)}.")
    name = body.get("name")
    if not isinstance(name, str) or not name:
        raise BotError("name is required.")
    base_sig = body.get("rules_base")
    if not isinstance(base_sig, str) or not base_sig:
        raise BotError("rules_base is required.")
    current = list(settings.rules)
    match = next((rule for rule in current if rule.name == name), None)
    if match is None:
        raise BotError(f"Unknown rule name: {name!r}.")
    if "requires_approval" in body and body["requires_approval"] != match.requires_approval:
        raise BotError(f"Cannot change requires_approval for {name!r}.")
    if "enabled" in body and not isinstance(body["enabled"], bool):
        raise BotError(f"{name}: enabled must be true or false.")
    if "params" in body and not isinstance(body["params"], dict):
        raise BotError(f"{name}: params must be an object.")
    submitted = []
    for rule in current:
        item = rule.model_dump(mode="json")
        if rule.name == name:
            if "enabled" in body:
                item["enabled"] = body["enabled"]
            if "params" in body:
                merged = dict(item.get("params") or {})
                merged.update(body["params"])
                item["params"] = merged
        submitted.append(item)
    try:
        prepared = prepare_rules_update(current, submitted, base_signature=base_sig)
    except RulesConflict as exc:
        raise BotConflict(str(exc)) from exc
    except SettingsEditError as exc:
        raise BotError(str(exc)) from exc
    patch = {"rules": prepared}
    before = settings.model_dump(mode="json")
    _apply_patch(settings, patch)
    values = _leaf_diff(before, settings.model_dump(mode="json"))
    if values:
        _save_patch(patch)
        _record(audit, actor, "update_rule", values)
    return {
        "ok": True,
        "changed": sorted(values),
        "values": _scrub(values),
        "rules_signature": rules_signature(settings.rules),
    }


def list_audit(audit: Any, limit: int = 50) -> dict:
    """Config, kill-switch, and scan-request rows only. Other audit types stay out."""
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 200:
        limit = 50
    marks = ",".join("?" for _ in _AUDIT_TYPES)
    rows = audit.db.conn.execute(
        f"SELECT ts, event_type, source, payload FROM audit "
        f"WHERE event_type IN ({marks}) ORDER BY id DESC LIMIT ?",
        (*_AUDIT_TYPES, limit),
    ).fetchall()
    events = []
    for row in rows:
        item = dict(row)
        payload = item.get("payload")
        if isinstance(payload, str):
            item["payload"] = json.loads(payload)
        events.append(_scrub(item))
    return {"events": events}

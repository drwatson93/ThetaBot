"""Robinhood agentic MCP broker, read-only.

The app is an MCP client of https://agent.robinhood.com/mcp/trading. This adapter
reads accounts, positions, portfolio, and index levels. It does not place, cancel,
review, replace, or exercise orders.

``connect()`` calls ``list_tools()`` once and maps a few logical roles to tool names
by exact name. Market data, earnings, and company data call ``_read`` with a name
from ``READ_ONLY_MCP_TOOLS``. A name outside that set never opens a session.

A tool name is sent to the session only when it is an exact member of
``READ_ONLY_MCP_TOOLS``. There is no flag, env var, or config key that can
widen that set. ``orders_possible()`` is false when this class exposes no
order method and the allowlist contains no write name.

Session model: a fresh MCP session per call. Under OAuth the sessions share one
provider and a lock. Robinhood rotates the refresh token on each use, so concurrent
refreshes would invalidate each other.

Requires the 'mcp' extra (``pip install -e .[mcp]``) and a Robinhood login
(``data/rh_oauth.json`` or ROBINHOOD_MCP_TOKEN).
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from ..config import get_secret
from ..domain.enums import Direction, OptionType, PositionStatus, Strategy
from ..domain.models import EquityHolding, Position
from ..errors import is_transient_connect_error
from .base import BrokerCapabilities, ExecutionBroker

log = logging.getLogger("agentic.brokers.rh_mcp")


def _safe_failure(exc: BaseException) -> str:
    """Sanitized failure text. Imported lazily so this module does not import services at load."""
    from ..services.live_positions import format_broker_failure
    return format_broker_failure(exc)

MCP_URL = "https://agent.robinhood.com/mcp/trading"

# Display string for /health and the rules list. Not a permission. Nothing reads
# an env var or config key to decide whether a tool call is allowed.
REAL_ORDERS_LOCK_LABEL = "Real orders: HARD DISABLED in code"

# Write and order tool names. A prefix must have a non-empty suffix, so a bare
# "place_" is not a tool. The exact set covers write names that do not use those
# prefixes. None of these are on READ_ONLY_MCP_TOOLS.
_WRITE_TOOL_PREFIXES = (
    "place_",
    "cancel_",
    "replace_",
    "review_",
    "preview_",
    "submit_",
    "exercise_",
)
_WRITE_TOOL_EXACT = frozenset({
    "add_to_watchlist",
    "create_alert",
    "create_scan",
    "run_scan",
})
# Method names that would be an order surface: one of these words plus "order".
_ORDER_METHOD_MARKERS = ("place", "cancel", "exercise", "submit")


class RobinhoodWriteBlocked(RuntimeError):
    """Raised when a tool name is not an exact read-allowlist entry."""


def _is_write_tool_name(name: str) -> bool:
    """True for a write or order tool name. Not used as a permission switch."""
    text = str(name).strip()
    if text in _WRITE_TOOL_EXACT:
        return True
    return any(
        text.startswith(prefix) and len(text) > len(prefix) for prefix in _WRITE_TOOL_PREFIXES
    )


def _adapter_exposes_order_method(cls: type) -> bool:
    """True when the class has an order method or a write-tool attribute."""
    for name in dir(cls):
        folded = name.lower()
        if "order" in folded and any(marker in folded for marker in _ORDER_METHOD_MARKERS):
            return True
        if _is_write_tool_name(folded.lstrip("_")):
            return True
    return False


# Exact tool names this adapter may read. Unknown names are denied. There is no
# substring match: a positions or history tool must not satisfy an order role.
READ_ONLY_MCP_TOOLS: frozenset[str] = frozenset({
    "get_accounts",
    "get_earnings_results",
    "get_equity_fundamentals",
    "get_equity_historicals",
    "get_equity_positions",
    "get_equity_quotes",
    "get_financials",
    "get_index_quotes",
    "get_indexes",
    "get_option_chains",
    "get_option_instruments",
    "get_option_positions",
    "get_option_quotes",
    "get_portfolio",
})


def assert_mcp_tool_allowed(name: str) -> None:
    """Refuse any MCP tool that is not on the read-only allowlist.

    Runs before a session is opened. The only accept path is an exact name in
    ``READ_ONLY_MCP_TOOLS``. No env var, config key, or flag is read.
    """
    if name in READ_ONLY_MCP_TOOLS:
        return
    log.error(
        "Refusing Robinhood MCP tool %r before any network call "
        "(not on the read-only allowlist).",
        name,
    )
    raise RobinhoodWriteBlocked(
        f"refusing Robinhood MCP tool {name!r}: not on the read-only allowlist"
    )


def require_read_only_tool(name: str) -> None:
    """Reject any tool name that is not an exact ``READ_ONLY_MCP_TOOLS`` entry.

    Independent of ``assert_mcp_tool_allowed`` so patching one does not skip
    the other. Callers run this before opening a session. No off switch.
    """
    if name in READ_ONLY_MCP_TOOLS:
        return
    log.error(
        "Refusing Robinhood MCP tool %r before any network call "
        "(not on the read-only allowlist).",
        name,
    )
    raise RobinhoodWriteBlocked(
        f"refusing Robinhood MCP tool {name!r}: not on the read-only allowlist"
    )


def orders_possible() -> bool:
    """Whether this process can send a write or order tool.

    True only when the adapter class exposes an order method, or the read
    allowlist contains a write name. Env, config, and flags are not consulted.
    """
    if _adapter_exposes_order_method(RobinhoodMCPBroker):
        return True
    return any(_is_write_tool_name(name) for name in READ_ONLY_MCP_TOOLS)


# Logical role -> exact MCP tool name. A tool is mapped only when list_tools
# returned that name. Substring hints are intentionally absent.
_EXACT_ROLES: dict[str, str] = {
    "list_positions": "get_option_positions",
    "option_instruments": "get_option_instruments",
    "get_portfolio": "get_portfolio",
    "equity_positions": "get_equity_positions",
}

class RobinhoodMCPBroker(ExecutionBroker):
    # Unrecognized reply list keys already warned about. Once per process, so a
    # stable unknown shape does not warn on every poll.
    _unknown_record_keys_logged: set[str] = set()
    _POSITION_POLL_LOG_SECONDS = 15 * 60

    def __init__(self, url: str = MCP_URL, account_number: str = "", settings=None):
        self.url = url
        self._account_number = str(account_number or "").strip()
        self._settings = settings
        # Blank config is filled once from get_accounts. A non-connect miss is remembered so
        # the monitor does not call get_option_positions (and log) on every poll. A connect
        # failure is not remembered; the caller retries it.
        self._account_lookup_done = False
        self._account_unresolved = False
        self._account_missing_logged = False
        self._token = get_secret("ROBINHOOD_MCP_TOKEN")
        self._tools: list[str] = []
        self._tool_defs: dict[str, dict] = {}  # tool name -> {description, input_schema} (diagnostic)
        self._roles: dict[str, str] = {}     # logical role -> exact tool name
        self._connected = False
        self._index_ids: dict[str, str] = {}  # index symbol -> instrument id (cached)
        # OAuth: ONE shared provider + a lock that serializes MCP sessions. Robinhood rotates the
        # refresh token on every use, so two concurrent loops (monitor/reconcile/scanner) refreshing
        # at once invalidate each other's token and drop to a full interactive re-auth — the cause of
        # the recurring manual re-logins. Serializing sessions keeps the rotated token consistent and
        # persisted between calls, so refresh stays headless.
        self._provider: Any = None
        self._session_lock = asyncio.Lock()
        # Position-poll INFO line: last counts, and when they were logged.
        self._position_poll_sig: tuple | None = None
        self._position_poll_at: float = 0.0

    # ------------------------------------------------------------------ lifecycle
    async def connect(self) -> None:
        """Open an MCP session, probe available tools, and resolve tool roles (Task #1)."""
        if not self._sdk_available():
            log.warning("mcp SDK not installed; install the 'mcp' extra. RH MCP unavailable.")
            return
        from .rh_oauth import maybe_seed_oauth_from_env, oauth_available
        if maybe_seed_oauth_from_env():
            log.info("Seeded data/rh_oauth.json from RH_OAUTH_JSON env (first boot).")
        if not self._token and not oauth_available():
            log.warning("No Robinhood auth (set ROBINHOOD_MCP_TOKEN, or run rh_login to create "
                        "data/rh_oauth.json); cannot connect to Robinhood MCP.")
            return

        try:
            async with self._session() as session:
                result = await session.list_tools()
                self._tools = [t.name for t in result.tools]
                self._tool_defs = {
                    t.name: {"description": getattr(t, "description", None),
                             "input_schema": getattr(t, "inputSchema", None)}
                    for t in result.tools
                }
        except Exception as exc:  # noqa: BLE001 — never crash startup on a broker probe
            log.warning("Robinhood MCP connect/list_tools failed: %s", exc)
            return

        self._connected = True
        log.warning(
            "Robinhood MCP is allowlist-only (%s). No order method is exposed.",
            REAL_ORDERS_LOCK_LABEL,
        )
        self._roles = self._resolve_roles(self._tools)
        # get_option_positions and get_portfolio both require account_number. A blank
        # config value is filled from get_accounts before the first read.
        await self._ensure_account_number()
        log.info("Robinhood MCP connected: %d tools, read_only=True", len(self._tools))
        log.info("Robinhood MCP tools: %s", ", ".join(sorted(self._tools)) or "(none)")
        log.info("Resolved tool roles: %s", self._roles or "(none)")

    def capabilities(self) -> BrokerCapabilities:
        # Order flags stay false even when list_tools included order tools.
        # /control/broker-status reads these fields and must not say the account can trade.
        if not self._connected:
            note = "Not connected (token/SDK missing or probe failed)"
        elif not self._account_number:
            note = (
                "Connected, but no Robinhood account is resolved. "
                "Set robinhood.account_number. Position reads are skipped."
            )
        elif "list_positions" not in self._roles:
            note = "Connected. Read-only. get_option_positions is not available."
        else:
            note = "Connected. Read-only. Orders are hard-disabled."
        # Both flags follow the allowlist and the class shape. list_tools cannot
        # turn either flag on, and no env or config key is consulted.
        supports_orders = orders_possible()
        return BrokerCapabilities(
            name="robinhood_mcp",
            supports_options_orders=supports_orders,
            is_paper=False,
            supports_equity_orders=supports_orders,
            notes=note,
        )

    # ------------------------------------------------------------------ reads
    async def _ensure_account_number(self, account_number: str | None = None) -> str:
        """Account number for a read that requires one.

        An explicit argument wins (multi-account calculator). Otherwise the configured
        ``robinhood.account_number``. When that is blank, one ``get_accounts`` read fills
        it: the single ``agentic_allowed`` account, or the only account on the login.
        Several accounts and no single agentic account are not guessed. The value is
        never logged. A failed lookup is remembered and warned once. A connect failure
        is not remembered: it propagates so the caller can retry it.
        """
        explicit = str(account_number or "").strip()
        if explicit:
            return explicit
        current = str(self._account_number or "").strip()
        if current:
            return current
        if self._account_lookup_done:
            return ""
        if not self._connected or "get_accounts" not in self._tools:
            self._account_lookup_done = True
            self._warn_account_missing()
            return ""
        try:
            accounts = await self._load_account_records()
        except Exception as exc:  # noqa: BLE001 — a lookup miss must not spam the monitor
            # A dropped TLS session is not "no account". Leave the lookup unset so the
            # caller can retry, and let the connect error surface.
            if is_transient_connect_error(exc):
                raise
            self._account_lookup_done = True
            log.warning("Account lookup failed: %s", _safe_failure(exc))
            self._warn_account_missing()
            return ""
        self._account_lookup_done = True
        picked = self._pick_account_number(accounts)
        if not picked:
            self._warn_account_missing()
            return ""
        self._account_number = picked
        self._account_unresolved = False
        log.info(
            "Resolved Robinhood account from get_accounts; robinhood.account_number was unset."
        )
        return picked

    def _warn_account_missing(self) -> None:
        self._account_unresolved = True
        if self._account_missing_logged:
            return
        self._account_missing_logged = True
        log.warning(
            "robinhood.account_number is unset and get_accounts did not identify one account. "
            "Open-position and buying-power reads are skipped."
        )

    @staticmethod
    def _pick_account_number(accounts: list[dict[str, Any]]) -> str:
        """The one account a blank config can use, or ``""`` when it is ambiguous."""
        numbered: list[tuple[str, bool]] = []
        for rec in accounts:
            if not isinstance(rec, dict):
                continue
            num = str(rec.get("account_number") or "").strip()
            if not num:
                continue
            flag = rec.get("agentic_allowed")
            agentic = flag is True or (
                isinstance(flag, str) and flag.strip().lower() == "true"
            )
            numbered.append((num, agentic))
        agentic_nums = [num for num, is_agentic in numbered if is_agentic]
        if len(agentic_nums) == 1:
            return agentic_nums[0]
        if len(numbered) == 1:
            return numbered[0][0]
        return ""

    async def get_open_positions(self, account_number: str | None = None) -> list[Position]:
        if not self._connected:
            return []
        role = self._roles.get("list_positions")
        if not role:
            log.debug("No list_positions tool resolved; returning [].")
            return []
        acct = await self._ensure_account_number(account_number)
        if not acct:
            return []
        raw = await self._read(role, self._list_positions_args(acct))
        records = self._position_records(raw)
        # get_option_positions records carry option_id but NOT strike / call-put — enrich
        # those from get_option_instruments (one batched lookup by id).
        option_ids = [str(r["option_id"]) for r in records if r.get("option_id")]
        instruments = await self._fetch_instruments(option_ids)
        positions: list[Position] = []
        drops = {
            "not_short": 0, "qty_0": 0, "missing_fields": 0,
            "instrument_lookup": 0, "other": 0,
        }
        for item in records:
            try:
                pos, reason = self._map_position_result(item, instruments)
            except Exception as exc:  # noqa: BLE001 — skip a malformed row, not the cycle
                drops["other"] += 1
                log.warning(
                    "Skipping unmappable position record (%s)", type(exc).__name__,
                )
                continue
            if reason:
                drops[reason] = drops.get(reason, 0) + 1
                continue
            if pos is None:
                drops["other"] += 1
                continue
            positions.append(pos)
        self._log_position_poll(acct, raw, len(records), len(positions), drops)
        return positions

    async def get_index_quote(self, symbol: str) -> float | None:
        """Current level of a market index (e.g. 'VIX'), or None if unavailable. Resolves the
        symbol to its instrument id via get_indexes (cached), then get_index_quotes. Best-effort:
        any failure or missing value returns None so the regime read degrades gracefully."""
        if not self._connected or "get_index_quotes" not in self._tools:
            return None
        try:
            iid = self._index_ids.get(symbol.upper())
            if iid is None:
                raw = await self._read("get_indexes", {})
                for rec in self._iter_records(raw):
                    for idx in (rec.get("indexes") or []):
                        sym, i = idx.get("symbol"), idx.get("id")
                        if sym and i:
                            self._index_ids[sym.upper()] = i
                iid = self._index_ids.get(symbol.upper())
            if not iid:
                return None
            raw = await self._read("get_index_quotes", {"instrument_ids": [iid]})
            for rec in self._iter_records(raw):
                for q in (rec.get("quotes") or ([rec] if isinstance(rec, dict) else [])):
                    if not isinstance(q, dict):
                        continue
                    for k in ("value", "last_value", "index_value", "last_trade_price", "price", "mark_price"):
                        v = q.get(k)
                        if v not in (None, ""):
                            try:
                                return float(v)
                            except (TypeError, ValueError):
                                pass
            return None
        except Exception as exc:  # noqa: BLE001 — index data is advisory; never break a scan
            log.warning("get_index_quote(%s) failed: %s", symbol, exc)
            return None

    async def get_buying_power(self, account_number: str | None = None) -> float:
        """Spendable cash/buying power for new CSPs, via the get_portfolio tool.

        Verified 2026-07-17 against a live account: RH nests the authoritative figure at
        ``buying_power.buying_power`` (a string), with top-level ``cash`` equal to it on a cash
        account. Read the nested field first, then fall back to a scalar / cash for other shapes.
        ``account_number`` overrides the configured account (read-only multi-account support).
        """
        role = self._roles.get("get_portfolio")
        if not role:
            return 0.0
        acct = await self._ensure_account_number(account_number)
        if not acct:
            return 0.0
        raw = await self._read(role, {"account_number": acct})
        rec = self._first_record(raw)
        bp = rec.get("buying_power")
        if isinstance(bp, dict):  # nested: {"buying_power": "1500.0000", ...}
            for k in ("buying_power", "unleveraged_buying_power"):
                v = bp.get(k)
                if v is not None:
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        pass
        for k in ("buying_power", "options_buying_power", "withdrawable_amount", "cash",
                  "portfolio_cash", "cash_available_for_withdrawal"):
            v = rec.get(k)
            if v is None or isinstance(v, dict):
                continue
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
        return 0.0

    async def get_equity_positions(self, account_number: str | None = None) -> list[EquityHolding]:
        """Long share positions for covered calls + assignment detection. ``account_number``
        overrides the configured account (read-only multi-account support).

        TODO(verify-live): confirm field names against a real get_equity_positions payload
        (RH conventionally: symbol, quantity, average_buy_price)."""
        role = self._roles.get("equity_positions")
        if not role:
            return []
        acct = await self._ensure_account_number(account_number)
        if not acct:
            return []
        raw = await self._read(role, {"account_number": acct})
        out: list[EquityHolding] = []
        for rec in self._iter_records(raw):
            sym = rec.get("symbol") or rec.get("ticker") or rec.get("chain_symbol")
            qty_raw = rec.get("quantity") or rec.get("shares") or 0
            cost = (rec.get("average_buy_price") or rec.get("average_cost")
                    or rec.get("avg_cost") or rec.get("cost_basis") or 0)
            try:
                qty = int(float(qty_raw))
            except (TypeError, ValueError):
                continue
            if not sym or qty <= 0:
                continue
            try:
                avg = float(cost)
            except (TypeError, ValueError):
                avg = 0.0
            out.append(EquityHolding(symbol=str(sym).upper(), quantity=qty, average_cost=avg))
        return out

    async def get_account_value(self, account_number: str | None = None) -> float:
        """Total account/portfolio value, for per-name % sizing. Falls back to buying power.
        ``account_number`` overrides the configured account (read-only multi-account support)."""
        val = await self._portfolio_field_async(
            ("total_value", "equity", "total_equity", "market_value", "portfolio_equity",
             "total_market_value"), account_number)
        return val if val > 0 else await self.get_buying_power(account_number)

    async def _portfolio_field_async(self, keys: tuple[str, ...],
                                     account_number: str | None = None) -> float:
        role = self._roles.get("get_portfolio")
        if not role:
            return 0.0
        acct = await self._ensure_account_number(account_number)
        if not acct:
            return 0.0
        raw = await self._read(role, {"account_number": acct})
        rec = self._first_record(raw)
        for k in keys:
            v = rec.get(k)
            if v is None or isinstance(v, dict):
                continue
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
        return 0.0

    async def _portfolio_field(self, keys: tuple[str, ...]) -> float:
        return await self._portfolio_field_async(keys)

    async def _load_account_records(self) -> list[dict[str, Any]]:
        """``get_accounts`` rows. Raises on a tool or connect failure (no fail-open)."""
        raw = await self._read("get_accounts", {})
        data = raw.get("data", raw) if isinstance(raw, dict) else {}
        accts = data.get("accounts") if isinstance(data, dict) else None
        return [a for a in (accts or []) if isinstance(a, dict)]

    async def list_accounts(self) -> list[dict[str, Any]]:
        """All Robinhood accounts on the login (READ-ONLY, for the advisory calculator only — never
        traded). Returns the raw per-account dicts (account_number, brokerage_account_type, nickname,
        agentic_allowed, option_level, type). The get_accounts tool is account-agnostic and isn't in
        the role map; its payload nests as ``{"data": {"accounts": [...]}}`` which ``_iter_records``
        doesn't unwrap, so index it directly. Fail-open to just the configured account."""
        fallback = [{"account_number": self._account_number}] if self._account_number else []
        if not self._connected or "get_accounts" not in self._tools:
            return fallback
        try:
            found = await self._load_account_records()
        except Exception as exc:  # noqa: BLE001 — advisory read; never raise
            log.warning("list_accounts failed: %s", _safe_failure(exc))
            return fallback
        return found or fallback

    # ------------------------------------------------------------------ MCP plumbing
    @staticmethod
    def _sdk_available() -> bool:
        try:
            import mcp  # noqa: F401
            return True
        except ImportError:
            return False

    @asynccontextmanager
    async def _session(self):
        """Yield an initialized MCP ClientSession against the trading endpoint.

        Auth: a static ROBINHOOD_MCP_TOKEN bearer (override, rare) if set; otherwise a SINGLE
        shared OAuth provider backed by data/rh_oauth.json. OAuth sessions are serialized by
        ``_session_lock`` so concurrent loops never race the refresh-token rotation — a parallel
        refresh would invalidate the token and force a manual re-login. Calls are short and
        infrequent, so one-at-a-time is a negligible cost for headless-refresh stability.
        """
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        if self._token:
            headers = {"Authorization": f"Bearer {self._token}"}
            async with streamablehttp_client(self.url, headers=headers) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session
        else:
            from .rh_oauth import FileTokenStorage, build_provider
            if self._provider is None:
                self._provider = build_provider(self.url, FileTokenStorage())
            async with self._session_lock:
                async with streamablehttp_client(self.url, auth=self._provider) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        yield session

    async def _read(self, name: str, arguments: dict[str, Any]) -> Any:
        """Read one allowlisted tool. Any other name raises before a session exists.

        Both guards are exact-name checks. Neither reads env, config, or a flag.
        """
        assert_mcp_tool_allowed(name)
        require_read_only_tool(name)
        async with self._session() as session:
            result = await session.call_tool(name, arguments=arguments)
        if getattr(result, "isError", False):
            raise RuntimeError(f"MCP tool {name} returned an error: {result}")
        # Prefer structured content; fall back to concatenated text blocks.
        structured = getattr(result, "structuredContent", None)
        if structured is not None:
            return structured
        texts = [getattr(c, "text", "") for c in getattr(result, "content", [])]
        return "".join(texts)

    async def _call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Same read as ``_read``.

        ``build_market_data`` and the dashboard option-interest route still look
        for this name. It is not a second call path.
        """
        return await self._read(name, arguments)

    @staticmethod
    def _resolve_roles(tools: list[str]) -> dict[str, str]:
        present = set(tools)
        return {
            role: tool for role, tool in _EXACT_ROLES.items() if tool in present
        }

    # ------------------------------------------------------------------ mapping seams
    # Shapes pinned against the live RH MCP schemas (2026-06-18); see module docstring.
    def _list_positions_args(self, account_number: str | None = None) -> dict[str, Any]:
        # get_option_positions requires account_number; nonzero=true → open only,
        # type=short → just the premium we sold (covered calls / cash-secured puts).
        return {"account_number": account_number or self._account_number,
                "nonzero": True, "type": "short"}

    @staticmethod
    def _iter_records(raw: Any) -> list[dict[str, Any]]:
        """Normalize a tool result into a list of record dicts.

        RH MCP wraps payloads as ``{"data": {...}, "guide": ...}`` — unwrap ``data`` first,
        then pull the inner collection (positions / orders / instruments / results / items).
        """
        if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
            raw = raw["data"]
        if isinstance(raw, list):
            return [r for r in raw if isinstance(r, dict)]
        if isinstance(raw, dict):
            for key in ("results", "positions", "orders", "instruments", "items"):
                val = raw.get(key)
                if isinstance(val, list):
                    return [r for r in val if isinstance(r, dict)]
            return [raw]
        return []

    @staticmethod
    def _position_records(raw: Any) -> list[dict[str, Any]]:
        """Position rows, including ``option_positions`` and one unknown list.

        Only this path may treat a single unrecognized list of dicts as the
        record list. ``_iter_records`` stays the shared shape so a portfolio
        ``equities`` list or a historicals ``bars`` list is left intact.
        The unknown list must be non-empty; an empty list is not a collection.
        """
        body: Any = raw
        if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
            body = raw["data"]
        if isinstance(body, list):
            return [r for r in body if isinstance(r, dict)]
        if not isinstance(body, dict):
            return []
        for key in (
            "results", "positions", "option_positions", "orders", "instruments", "items",
        ):
            val = body.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
        lists = [
            (key, val) for key, val in body.items()
            if isinstance(val, list) and all(isinstance(item, dict) for item in val)
        ]
        if len(lists) == 1 and lists[0][1]:
            key, val = lists[0]
            if key not in RobinhoodMCPBroker._unknown_record_keys_logged:
                RobinhoodMCPBroker._unknown_record_keys_logged.add(key)
                log.warning("Tool reply used unrecognized list key %s", key)
            return list(val)
        return [body]

    @classmethod
    def _first_record(cls, raw: Any) -> dict[str, Any]:
        """First record dict from a (possibly wrapped/listed) tool result, else ``{}``."""
        recs = cls._iter_records(raw)
        return recs[0] if recs else {}

    async def _fetch_instruments(self, option_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Map option_id -> instrument record (strike_price, type, chain_symbol, expiration).

        get_option_instruments accepts a comma-separated ``ids`` filter; returns ``{}`` if no
        instruments tool resolved (positions then fall back to any in-record fields)."""
        role = self._roles.get("option_instruments")
        if not role or not option_ids:
            return {}
        raw = await self._read(role, {"ids": ",".join(option_ids)})
        out: dict[str, dict[str, Any]] = {}
        for rec in self._iter_records(raw):
            iid = rec.get("id")
            if iid:
                out[str(iid)] = rec
        return out

    @staticmethod
    def _build_occ_symbol(
        underlying: str, expiration: date, option_type: OptionType, strike: float
    ) -> str:
        """Construct the OCC option symbol (RH instrument records don't include it)."""
        cp = "C" if option_type is OptionType.CALL else "P"
        return f"{underlying}{expiration:%y%m%d}{cp}{int(round(strike * 1000)):08d}"

    @staticmethod
    def _reply_key_names(raw: Any) -> str:
        """Key names only. Inner ``data`` keys are included so the list name shows.

        A reply ``{"data": {"option_positions": ...}, "guide": ...}`` logs as
        ``data,guide inner=option_positions``. Values are never included.
        """
        if isinstance(raw, list):
            return "list"
        if not isinstance(raw, dict):
            return "-"
        top = ",".join(sorted(str(k) for k in raw.keys())) or "-"
        data = raw.get("data")
        if isinstance(data, dict):
            inner = ",".join(sorted(str(k) for k in data.keys())) or "-"
            return f"{top} inner={inner}"
        return top

    def _log_position_poll(
        self, acct: str, raw: Any, raw_count: int, mapped: int, drops: dict[str, int],
    ) -> None:
        """One INFO line per poll, throttled unless the shape is hiding rows.

        Counts and key names only. The account is the last 4 digits. No tickers,
        amounts, or reply bodies. Always logged when raw rows exist and none map.
        """
        keys = self._reply_key_names(raw)
        signature = (
            raw_count, mapped,
            tuple(drops[k] for k in (
                "not_short", "qty_0", "missing_fields", "instrument_lookup", "other",
            )),
            keys,
        )
        now = time.monotonic()
        changed = signature != self._position_poll_sig
        elapsed = now - self._position_poll_at
        due = self._position_poll_at == 0.0 or elapsed >= self._POSITION_POLL_LOG_SECONDS
        forced = raw_count > 0 and mapped == 0
        if self._position_poll_sig is not None and not (changed or due or forced):
            return
        self._position_poll_sig = signature
        self._position_poll_at = now
        last4 = acct[-4:] if len(acct) >= 4 else "????"
        log.info(
            "Option position poll acct=****%s raw=%d keys=%s mapped=%d "
            "dropped=not_short:%d,qty_0:%d,missing_fields:%d,instrument_lookup:%d,other:%d",
            last4, raw_count, keys, mapped,
            drops["not_short"], drops["qty_0"], drops["missing_fields"],
            drops["instrument_lookup"], drops["other"],
        )

    @staticmethod
    def _map_position(
        rec: dict[str, Any], instruments: dict[str, dict[str, Any]]
    ) -> Position | None:
        pos, _reason = RobinhoodMCPBroker._map_position_result(rec, instruments)
        return pos

    @staticmethod
    def _map_position_result(
        rec: dict[str, Any], instruments: dict[str, dict[str, Any]]
    ) -> tuple[Position | None, str | None]:
        """Map a record, or ``(None, reason)`` when the row is dropped.

        Only SHORT option positions are relevant (we close premium we sold). The positions
        query already filters type=short, but we re-check defensively. Strike, call/put, and
        the OCC symbol come from the instrument lookup (``instruments`` keyed by option_id);
        chain_symbol/quantity/average_price/expiration come from the position record.

        Reasons: ``qty_0``, ``not_short``, ``missing_fields``, ``instrument_lookup``.

        TODO(verify-live): the position-record field names (quantity, average_price,
        type, chain_symbol, expiration_date) and the per-share-vs-per-contract scaling of
        average_price are inferred from the tool guide — confirm against a real RH short.
        """
        oid = str(rec.get("option_id") or "")
        inst = instruments.get(oid, {})
        lookup_failed = bool(oid) and oid not in instruments

        try:
            qty = int(float(rec.get("quantity") or rec.get("qty") or 0))
        except (TypeError, ValueError):
            return None, "other"
        if qty == 0:
            return None, "qty_0"
        # Short positions: type=short (RH), or negative qty, or an explicit sell side flag.
        side = str(rec.get("type") or rec.get("side") or rec.get("position_type") or "").lower()
        if not (qty < 0 or side in ("short", "sell", "sell_to_open")):
            return None, "not_short"

        opt_type = str(inst.get("type") or rec.get("option_type") or rec.get("type") or "").upper()
        option_type = OptionType.PUT if opt_type.startswith("P") else OptionType.CALL
        strategy = (
            Strategy.COVERED_CALL if option_type is OptionType.CALL else Strategy.CASH_SECURED_PUT
        )
        underlying = str(inst.get("chain_symbol") or rec.get("chain_symbol")
                         or rec.get("underlying") or "").upper()
        strike = float(inst.get("strike_price") or rec.get("strike_price") or rec.get("strike") or 0.0)
        exp_raw = (inst.get("expiration_date") or rec.get("expiration_date")
                   or rec.get("expiration") or rec.get("expiry"))
        expiration = date.fromisoformat(str(exp_raw)[:10]) if exp_raw else None
        credit = (rec.get("average_price") or rec.get("average_open_price")
                  or rec.get("credit_received") or rec.get("avg_price"))

        if expiration is None or credit is None or not underlying or strike <= 0:
            if lookup_failed:
                return None, "instrument_lookup"
            return None, "missing_fields"
        # VERIFIED LIVE 2026-07-22: RH's average_price is PER-CONTRACT dollars ($0.20/share x 100 =
        # 20.0), not per-share. Scale to per-share by the contract multiplier so credit_received
        # matches the rest of the system (per-share) — else P&L and the profit-target rule are 100x off.
        mult = float(rec.get("trade_value_multiplier") or 100)
        credit_per_share = abs(float(credit)) / (mult if mult > 0 else 100)
        occ = str(rec.get("occ_symbol") or rec.get("symbol")
                  or RobinhoodMCPBroker._build_occ_symbol(underlying, expiration, option_type, strike))
        return Position(
            occ_symbol=occ,
            underlying=underlying,
            option_type=option_type,
            strategy=strategy,
            direction=Direction.SHORT,
            quantity=abs(qty),
            strike=strike,
            expiration=expiration,
            credit_received=credit_per_share,
            open_avg_price=credit_per_share,
            broker_position_id=str(rec.get("id") or rec.get("position_id") or "") or None,
            option_id=oid or None,
            status=PositionStatus.OPEN,
        ), None

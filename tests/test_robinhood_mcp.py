"""RobinhoodMCPBroker mapping seams (pinned against live RH MCP schemas, 2026-06-18).

These cover OCC construction, data-envelope unwrapping, position mapping (record +
enriched instrument), and the account reads. Position-record field names are
best-effort and not asserted strictly.
"""
from datetime import date

import pytest

from agentic.brokers.robinhood_mcp import RobinhoodMCPBroker
from agentic.domain.enums import Direction, OptionType, Strategy


def _broker(account_number="1234567890", settings=None):
    from agentic.config import Settings
    # Reads still go through the hard lock. Live settings do not open a write path.
    if settings is None:
        settings = Settings(mode="live", i_understand_live_trading=True)
    return RobinhoodMCPBroker(account_number=account_number, settings=settings)








def test_build_occ_symbol():
    occ = RobinhoodMCPBroker._build_occ_symbol("AAPL", date(2026, 6, 22), OptionType.CALL, 250.0)
    assert occ == "AAPL260622C00250000"
    put = RobinhoodMCPBroker._build_occ_symbol("F", date(2026, 1, 16), OptionType.PUT, 12.5)
    assert put == "F260116P00012500"


def test_iter_records_unwraps_data_envelope():
    raw = {"data": {"positions": [{"a": 1}, {"a": 2}]}, "guide": "..."}
    recs = RobinhoodMCPBroker._iter_records(raw)
    assert recs == [{"a": 1}, {"a": 2}]
    # single-object payload under data
    one = RobinhoodMCPBroker._first_record({"data": {"id": "o1", "state": "filled"}})
    assert one == {"id": "o1", "state": "filled"}


def test_list_positions_args_filters_short_open():
    a = _broker()._list_positions_args()
    assert a == {"account_number": "1234567890", "nonzero": True, "type": "short"}


def test_map_position_enriches_from_instrument():
    rec = {
        "option_id": "oid-1", "type": "short", "quantity": 3,
        # $1.20/share credit -> RH reports per-contract 120.00 (x100 multiplier).
        "average_price": "120.00", "trade_value_multiplier": 100,
        "chain_symbol": "AAPL", "expiration_date": "2026-06-22",
    }
    instruments = {"oid-1": {
        "id": "oid-1", "strike_price": "250.0000", "type": "call",
        "chain_symbol": "AAPL", "expiration_date": "2026-06-22",
    }}
    pos = RobinhoodMCPBroker._map_position(rec, instruments)
    assert pos is not None
    assert pos.option_id == "oid-1"
    assert pos.option_type is OptionType.CALL
    assert pos.strategy is Strategy.COVERED_CALL
    assert pos.direction is Direction.SHORT
    assert pos.quantity == 3
    assert pos.strike == 250.0
    assert pos.occ_symbol == "AAPL260622C00250000"
    assert pos.credit_received == 1.2


def test_map_position_skips_long():
    rec = {"option_id": "oid-2", "type": "long", "quantity": 1,
           "average_price": "1.0", "chain_symbol": "AAPL", "expiration_date": "2026-06-22"}
    instruments = {"oid-2": {"id": "oid-2", "strike_price": "250", "type": "call"}}
    assert RobinhoodMCPBroker._map_position(rec, instruments) is None


def test_capabilities_requires_account_number():
    # Not connected yet -> read-only note, regardless of account.
    caps = _broker(account_number="").capabilities()
    assert caps.supports_options_orders is False
    assert caps.is_paper is False


@pytest.mark.asyncio
async def test_get_buying_power_reads_nested_field_and_account_value(monkeypatch):
    # Real get_portfolio shape verified 2026-07-17 against a live account.
    portfolio = {"data": {
        "total_value": "1500", "equity_value": "0", "options_value": "0", "cash": "1500",
        "pending_deposits": "0", "currency": "USD",
        "buying_power": {"buying_power": "1500.0000", "unleveraged_buying_power": "1500.0000",
                         "display_currency": "USD"},
    }}
    b = _broker()
    b._roles = {"get_portfolio": "get_portfolio"}

    async def fake_call(name, args):
        return portfolio

    monkeypatch.setattr(b, "_read", fake_call)
    assert await b.get_buying_power() == 1500.0       # nested buying_power.buying_power
    assert await b.get_account_value() == 1500.0      # top-level total_value


@pytest.mark.asyncio
async def test_get_buying_power_falls_back_to_scalar_and_cash(monkeypatch):
    b = _broker()
    b._roles = {"get_portfolio": "get_portfolio"}

    async def flat(name, args):
        return {"data": {"buying_power": "2200.50", "cash": "2200.50"}}   # scalar shape

    monkeypatch.setattr(b, "_read", flat)
    assert await b.get_buying_power() == 2200.5


def test_map_position_scales_per_contract_average_price():
    # VERIFIED LIVE 2026-07-22: RH average_price is per-CONTRACT dollars; must divide by 100.
    oid = "opt-abc"
    rec = {"option_id": oid, "quantity": "1", "type": "short", "average_price": "-20.0000",
           "trade_value_multiplier": 100, "expiration_date": "2026-07-31", "id": "pos1"}
    instruments = {oid: {"chain_symbol": "ONDS", "strike_price": "7.5", "type": "put",
                         "expiration_date": "2026-07-31"}}
    pos = RobinhoodMCPBroker._map_position(rec, instruments)
    assert pos is not None
    assert pos.credit_received == 0.20          # 20.0 per-contract / 100 = 0.20 per-share (NOT 20.0)
    assert pos.open_avg_price == 0.20
    assert pos.strike == 7.5 and pos.quantity == 1 and pos.underlying == "ONDS"


def test_map_position_defaults_multiplier_to_100():
    oid = "opt-x"
    rec = {"option_id": oid, "quantity": "2", "type": "short", "average_price": "35.0"}  # no mult
    instruments = {oid: {"chain_symbol": "F", "strike_price": "13", "type": "put",
                         "expiration_date": "2026-08-15"}}
    pos = RobinhoodMCPBroker._map_position(rec, instruments)
    assert pos is not None and pos.credit_received == 0.35   # 35.0 / 100


@pytest.mark.asyncio
async def test_oauth_sessions_serialized_and_provider_reused(monkeypatch):
    """Concurrent broker calls must serialize onto ONE shared OAuth provider so they never race
    the refresh-token rotation (the cause of the recurring manual re-logins)."""
    import asyncio
    from contextlib import asynccontextmanager

    import agentic.brokers.rh_oauth as oauth

    active = {"n": 0, "max": 0}
    builds = {"n": 0}

    def fake_build_provider(url, storage, **kw):
        builds["n"] += 1
        return object()

    monkeypatch.setattr(oauth, "build_provider", fake_build_provider)
    monkeypatch.setattr(oauth, "FileTokenStorage", lambda *a, **k: object())

    @asynccontextmanager
    async def fake_http(url, **kw):
        yield ("r", "w", None)

    class FakeSession:
        def __init__(self, r, w): ...
        async def __aenter__(self):
            active["n"] += 1
            active["max"] = max(active["max"], active["n"])
            return self
        async def __aexit__(self, *a):
            active["n"] -= 1
        async def initialize(self): ...
        async def call_tool(self, name, arguments=None):
            await asyncio.sleep(0)  # a real race would interleave here if sessions weren't serialized
            return type("R", (), {"isError": False, "structuredContent": {"ok": name}, "content": []})()

    monkeypatch.setattr("mcp.client.streamable_http.streamablehttp_client", fake_http)
    monkeypatch.setattr("mcp.ClientSession", FakeSession)

    b = RobinhoodMCPBroker(account_number="acct")
    b._token = None  # force the OAuth path

    results = await asyncio.gather(*[b._call_tool("get_accounts", {}) for _ in range(5)])

    assert active["max"] == 1          # never two OAuth sessions open at once (serialized)
    assert builds["n"] == 1            # provider built once and reused across all calls
    assert all(r == {"ok": "get_accounts"} for r in results)








# --- multi-account reads (advisory calculator; read-only) ----------------------------------------

@pytest.mark.asyncio
async def test_list_accounts_parses_nested_accounts(monkeypatch):
    b = _broker()
    b._connected = True
    b._tools = ["get_accounts", "get_portfolio"]

    async def fake(name, args):
        assert name == "get_accounts"
        return {"data": {"accounts": [
            {"account_number": "A1", "agentic_allowed": True, "brokerage_account_type": "individual"},
            {"account_number": "A2", "agentic_allowed": False, "brokerage_account_type": "ira_roth"},
        ]}}

    monkeypatch.setattr(b, "_read", fake)
    accts = await b.list_accounts()
    assert [a["account_number"] for a in accts] == ["A1", "A2"]
    assert accts[0]["agentic_allowed"] is True


@pytest.mark.asyncio
async def test_list_accounts_failopen_when_tool_absent():
    b = _broker(account_number="1234567890")
    b._connected = True
    b._tools = ["get_portfolio"]                 # no get_accounts tool
    assert await b.list_accounts() == [{"account_number": "1234567890"}]


@pytest.mark.asyncio
async def test_reads_use_account_override(monkeypatch):
    b = _broker()                                 # configured 1234567890
    b._roles = {"equity_positions": "get_equity_positions", "get_portfolio": "get_portfolio"}
    seen = []

    async def fake(name, args):
        seen.append((name, args.get("account_number")))
        return {"data": {"results": [], "buying_power": "0"}}

    monkeypatch.setattr(b, "_read", fake)
    await b.get_equity_positions("OTHER1")
    await b.get_buying_power("OTHER2")
    assert ("get_equity_positions", "OTHER1") in seen
    assert ("get_portfolio", "OTHER2") in seen


def test_get_index_quote_resolves_and_parses(monkeypatch):
    import asyncio
    b = _broker()
    b._connected = True
    b._tools = ["get_indexes", "get_index_quotes"]
    calls = []

    async def fake_call(name, args):
        calls.append((name, args))
        if name == "get_indexes":
            return {"data": {"indexes": [{"symbol": "VIX", "id": "vix-id-123"}]}}
        if name == "get_index_quotes":
            assert args == {"instrument_ids": ["vix-id-123"]}
            return {"data": {"quotes": [{"value": "18.75", "state": "active"}]}}
        raise AssertionError(name)

    monkeypatch.setattr(b, "_read", fake_call)
    val = asyncio.run(b.get_index_quote("VIX"))
    assert val == 18.75
    assert b._index_ids["VIX"] == "vix-id-123"          # id cached
    # second call reuses the cached id (no second get_indexes)
    asyncio.run(b.get_index_quote("VIX"))
    assert [c[0] for c in calls].count("get_indexes") == 1


def test_get_index_quote_none_when_tool_absent():
    import asyncio
    b = _broker()
    b._connected = True
    b._tools = []                                        # no index tools
    assert asyncio.run(b.get_index_quote("VIX")) is None

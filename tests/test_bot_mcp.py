"""Bot MCP server at /mcp. In-process ASGI client, fakes, and synthetic names only."""
from __future__ import annotations

import ast
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from agentic.brokers.robinhood_mcp import READ_ONLY_MCP_TOOLS
from agentic.domain.enums import AuditEventType
from agentic.web.mcp_server import BOT_MCP_TOOL_NAMES, BOT_MCP_TOOLS, shape_mcp_payload
from tests.conftest import TEST_CONTROL_TOKEN
from tests.test_bot_scan import (
    ACCOUNT, HEADER_VALUE, KEY_ID, SECRET, WEBHOOK_URL, _Book, _auth, _close_window, _wire,
)

EXPECTED_TOOLS = (
    "list_watchlist",
    "add_tickers",
    "remove_tickers",
    "get_criteria",
    "update_criteria",
    "list_rules",
    "update_rule",
    "list_audit",
    "pause_scanner",
    "resume_scanner",
    "run_scan",
    "get_scan_status",
    "list_hits",
    "get_hit",
    "test_webhook",
    "get_health",
)

# Robinhood write and order-history names. run_scan is a ThetaBot tool, so it is
# not in this set. Prefixes cover the rest of the write surface.
_WRITE_NAMES = frozenset({
    "get_option_orders",
    "get_equity_orders",
    "get_crypto_orders",
    "add_to_watchlist",
    "create_alert",
    "create_scan",
    "place_option_order",
    "place_equity_order",
    "place_crypto_order",
    "place_advanced_order",
    "cancel_option_order",
    "cancel_equity_order",
    "cancel_crypto_order",
    "cancel_advanced_order",
    "cancel_order",
    "review_option_order",
    "review_equity_order",
    "review_advanced_order",
    "review_open_order",
    "preview_crypto_order",
    "exercise_option",
    "replace_option_order",
    "submit_open_order",
    "submit_close_order",
    "submit_equity_order",
})
_WRITE_PREFIXES = (
    "place_", "cancel_", "review_", "preview_", "submit_", "exercise_", "replace_",
)


def _payload(result):
    if isinstance(result.structuredContent, dict):
        return result.structuredContent
    return json.loads(result.content[0].text)


def _keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key)
            yield from _keys(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _keys(value)


def _assert_clean(result) -> None:
    body = _payload(result)
    blob = json.dumps({"structured": body, "text": [block.text for block in result.content]})
    assert ACCOUNT not in blob
    assert SECRET not in blob
    assert WEBHOOK_URL not in blob
    assert HEADER_VALUE not in blob
    for key in _keys(body):
        assert key.casefold() not in {"account_number", "account", "balance", "balances"}


@asynccontextmanager
async def _session(app, headers):
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=headers,
        ) as http:
            async with streamable_http_client(
                "http://test/mcp", http_client=http, terminate_on_close=False,
            ) as (read, write, _session_id):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    yield session, init


def test_catalog_rejects_order_and_robinhood_tool_names():
    names = set(BOT_MCP_TOOL_NAMES)
    assert BOT_MCP_TOOL_NAMES == EXPECTED_TOOLS
    assert "run_scan" in names
    for name in names:
        stem = name.lstrip("_")
        assert not any(
            stem.startswith(prefix) and len(stem) > len(prefix) for prefix in _WRITE_PREFIXES
        ), name
    assert "get_option_orders" not in names
    assert names.isdisjoint(READ_ONLY_MCP_TOOLS)
    assert names.isdisjoint(_WRITE_NAMES)
    for tool in BOT_MCP_TOOLS:
        assert "only alerts" in tool.description
        assert "cannot trade" in tool.description


def test_mcp_module_does_not_import_the_broker_client():
    source = Path(shape_mcp_payload.__code__.co_filename).read_text(encoding="utf-8")
    tree = ast.parse(source)
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
        elif isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
    assert all("brokers" not in module for module in modules)
    assert "streamablehttp_client" not in source
    assert "RobinhoodMCPBroker" not in source


def test_shape_drops_account_balance_and_webhook_text(monkeypatch):
    monkeypatch.setenv("TRADE_ALERT_URL", WEBHOOK_URL)
    monkeypatch.setenv("TRADE_ALERT_HEADER_VALUE", HEADER_VALUE)
    monkeypatch.setenv("BOT_API_KEYS", f"{KEY_ID}:{SECRET}")
    deps = SimpleNamespace(
        settings=SimpleNamespace(robinhood=SimpleNamespace(account_number=ACCOUNT)),
    )
    shaped = shape_mcp_payload(deps, {
        "account_number": ACCOUNT,
        "account": {"id": ACCOUNT},
        "balance": "88421.55",
        "balances": {"cash": "1"},
        "note": f"see {WEBHOOK_URL} {HEADER_VALUE} {ACCOUNT} {SECRET}",
        "nested": [{"Balance": "9", "ok": True}],
    })
    blob = json.dumps(shaped)
    assert ACCOUNT not in blob
    assert SECRET not in blob
    assert WEBHOOK_URL not in blob
    assert HEADER_VALUE not in blob
    assert "balance" not in {key.casefold() for key in _keys(shaped)}
    assert shaped["nested"] == [{"ok": True}]


def test_mcp_bearer_required_and_control_token_rejected(tmp_path, monkeypatch):
    client, _deps, _audit, _scanner = _wire(tmp_path, monkeypatch, book=None)
    app = client.app
    missing = client.post("/mcp", auth=None)
    assert missing.status_code == 401
    assert missing.json()["detail"] == "Unauthorized"
    assert missing.headers["www-authenticate"].lower().startswith("bearer")
    bad = client.post("/mcp", headers=_auth("nope"), auth=None)
    assert bad.status_code == 401
    basic_only = client.post("/mcp")
    assert basic_only.status_code == 401
    query = client.post(f"/mcp?token={SECRET}", auth=None)
    assert query.status_code == 401
    assert SECRET not in query.text
    control = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {TEST_CONTROL_TOKEN}"},
        auth=None,
    )
    assert control.status_code == 401
    assert TEST_CONTROL_TOKEN not in control.text
    monkeypatch.setenv("BOT_API_KEYS", "")
    empty = client.post("/mcp", headers=_auth(), auth=None)
    assert empty.status_code == 401
    health = client.get("/health", auth=None)
    assert health.status_code == 200
    assert health.json()["orders_hard_disabled"] is True

    monkeypatch.setenv("BOT_API_KEYS", f"{KEY_ID}:{SECRET}")
    with TestClient(app) as live:
        ignored = live.post(
            f"/mcp?token={SECRET}",
            headers=_auth(),
            content=b"not-json",
            auth=None,
        )
        assert ignored.status_code != 401
        assert SECRET not in ignored.text
        spec = live.get("/openapi.json", auth=None)
        assert spec.status_code == 200
        assert "/mcp" not in spec.json().get("paths", {})


@pytest.mark.asyncio
async def test_list_tools_matches_the_bot_catalog(tmp_path, monkeypatch):
    client, _deps, _audit, _scanner = _wire(tmp_path, monkeypatch, book=None)
    async with _session(client.app, _auth()) as (session, init):
        assert init.instructions
        assert "cannot trade" in init.instructions
        assert "only alerts" in init.instructions
        listed = await session.list_tools()
    assert [tool.name for tool in listed.tools] == list(EXPECTED_TOOLS)
    assert [(tool.name, tool.description) for tool in listed.tools] == [
        (tool.name, tool.description) for tool in BOT_MCP_TOOLS
    ]


@pytest.mark.asyncio
async def test_add_tickers_is_visible_to_rest_and_audited_as_mcp(tmp_path, monkeypatch):
    client, deps, audit, _scanner = _wire(tmp_path, monkeypatch, book=None)
    async with _session(client.app, _auth()) as (session, _init):
        added = await session.call_tool("add_tickers", {"tickers": ["AAA"]})
    assert added.isError is False
    assert "AAA" in _payload(added)["tickers"]
    _assert_clean(added)
    listed = client.get("/api/bot/watchlist", headers=_auth(), auth=None)
    assert listed.status_code == 200
    assert "AAA" in listed.json()["tickers"]
    assert "AAA" in deps.settings.entry.watchlist
    row = audit.latest(AuditEventType.CONFIG_EDIT)
    assert row["payload"]["transport"] == "mcp"
    assert row["payload"]["actor"] == KEY_ID
    assert row["payload"]["tool"] == "add_tickers"
    blob = json.dumps(row)
    assert SECRET not in blob
    assert ACCOUNT not in blob


@pytest.mark.asyncio
async def test_resume_refuses_owner_and_safety_and_releases_a_bot_pause(tmp_path, monkeypatch):
    client, deps, audit, _scanner = _wire(tmp_path, monkeypatch, book=None)
    deps.killswitch.pause("auto-trip: 3 consecutive broker errors")
    async with _session(client.app, _auth()) as (session, _init):
        safety = await session.call_tool("resume_scanner", {})
        assert safety.isError is True
        assert _payload(safety)["code"] == 409
        assert _payload(safety)["error"] == "pause owned by safety; needs Mario"
        assert deps.killswitch.is_paused() is True

        deps.killswitch.resume("mario")
        deps.killswitch.pause("manual")
        owner = await session.call_tool("resume_scanner", {})
        assert owner.isError is True
        assert _payload(owner)["code"] == 409
        assert _payload(owner)["error"] == "pause owned by owner; needs Mario"
        assert deps.killswitch.is_paused() is True
        _assert_clean(owner)

        deps.killswitch.resume("mario")
        paused = await session.call_tool("pause_scanner", {"reason": "bot pause"})
        assert paused.isError is False
        assert _payload(paused) == {"paused": True, "reason": "bot pause"}
        resumed = await session.call_tool("resume_scanner", {"reason": "bot resume"})
        assert resumed.isError is False
        assert _payload(resumed)["paused"] is False
        assert deps.killswitch.is_paused() is False
        _assert_clean(resumed)
    row = audit.latest(AuditEventType.KILLSWITCH)
    assert row["source"] == f"bot:{KEY_ID}"
    assert row["payload"]["actor"] == KEY_ID
    assert row["payload"]["transport"] == "mcp"
    assert SECRET not in json.dumps(row)


@pytest.mark.asyncio
async def test_rest_scan_then_mcp_scan_is_rate_limited(tmp_path, monkeypatch):
    _close_window(monkeypatch)
    client, _deps, audit, _scanner = _wire(tmp_path, monkeypatch, book=_Book())
    first = client.post("/api/bot/run_scan", json={}, headers=_auth(), auth=None)
    assert first.status_code == 200, first.text
    async with _session(client.app, _auth()) as (session, _init):
        second = await session.call_tool("run_scan", {})
    assert second.isError is True
    body = _payload(second)
    assert body["code"] == 429
    assert body["error"] == "scan requested too soon"
    assert 1 <= body["retry_after"] <= 300
    _assert_clean(second)
    row = audit.latest(AuditEventType.SCAN_REQUEST)
    assert row["payload"]["status"] == "rate_limited"
    assert row["payload"]["actor"] == KEY_ID
    assert row["payload"]["transport"] == "mcp"
    assert SECRET not in json.dumps(row)


@pytest.mark.asyncio
async def test_tool_responses_omit_account_balance_and_webhook(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADE_ALERT_URL", WEBHOOK_URL)
    monkeypatch.setenv("TRADE_ALERT_HEADER_VALUE", HEADER_VALUE)

    async def _send(self):
        return {"ok": False, "error": f"down {WEBHOOK_URL} {HEADER_VALUE} {ACCOUNT}"}

    monkeypatch.setattr("agentic.notify.trade_alerts.TradeAlerts.send_test", _send)
    client, _deps, _audit, scanner = _wire(tmp_path, monkeypatch, book=_Book())
    scanner.last_error = f"TimeoutError account {ACCOUNT} balance 88421.55 {WEBHOOK_URL}"
    async with _session(client.app, _auth()) as (session, _init):
        results = [
            await session.call_tool("list_watchlist", {}),
            await session.call_tool("get_criteria", {}),
            await session.call_tool("list_rules", {}),
            await session.call_tool("list_audit", {}),
            await session.call_tool("get_scan_status", {}),
            await session.call_tool("list_hits", {}),
            await session.call_tool("get_hit", {"alert_id": "missing"}),
            await session.call_tool("test_webhook", {}),
            await session.call_tool("get_health", {}),
            await session.call_tool("add_tickers", {"tickers": ["not a ticker"]}),
        ]
    for item in (results[0], results[1], results[2], results[3], results[4], results[5], results[7], results[8]):
        assert item.isError is False
    codes = [_payload(item).get("code") for item in results]
    assert codes[6] == 404
    assert _payload(results[6])["error"] == "hit not found"
    assert codes[9] == 400
    assert _payload(results[9])["error"] == "Invalid ticker: 'NOT A TICKER'."
    webhook = _payload(results[7])
    assert webhook["ok"] is False
    assert webhook["alerts"]["webhook_configured"] is True
    status = _payload(results[4])
    assert status["last_error"] is None
    assert status["orders_hard_disabled"] is True
    health = _payload(results[8])
    assert health["status"] == "ok"
    assert health["orders_hard_disabled"] is True
    for item in results:
        _assert_clean(item)
    assert "88421.55" not in json.dumps(_payload(results[4]))
    # The public health route stays open. The tool is the one that required a key.
    public = client.get("/health", auth=None)
    assert public.status_code == 200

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
from agentic.web.mcp_server import (
    BOT_MCP_TOOL_NAMES, BOT_MCP_TOOLS, _pattern_match, _suffix_match,
    admit_transport_headers, mcp_security_settings, shape_mcp_payload,
)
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
    assert status["orders_possible"] is False
    health = _payload(results[8])
    assert health["status"] == "ok"
    assert health["orders_hard_disabled"] is True
    assert health["orders_possible"] is False
    for item in results:
        _assert_clean(item)
    assert "88421.55" not in json.dumps(_payload(results[4]))
    # The public health route stays open. The tool is the one that required a key.
    public = client.get("/health", auth=None)
    assert public.status_code == 200


def _no_location(response, secret: str) -> None:
    assert response.status_code == 401
    assert "location" not in {name.lower() for name in response.headers}
    assert secret not in response.text
    for value in response.headers.values():
        assert secret not in value


def test_mcp_get_and_delete_without_bearer_are_401(tmp_path, monkeypatch):
    client, *_ = _wire(tmp_path, monkeypatch, book=None)
    for method in ("GET", "DELETE"):
        response = client.request(method, "/mcp", auth=None, follow_redirects=False)
        _no_location(response, SECRET)
    forged = "forged-session-id"
    for method in ("GET", "POST", "DELETE"):
        response = client.request(
            method,
            "/mcp",
            headers={"Mcp-Session-Id": forged},
            auth=None,
            follow_redirects=False,
        )
        _no_location(response, SECRET)
        assert forged not in response.text
        assert "location" not in {name.lower() for name in response.headers}


@pytest.mark.asyncio
async def test_loose_mcp_paths_reject_without_redirect_or_query_echo(tmp_path, monkeypatch):
    client, *_ = _wire(tmp_path, monkeypatch, book=None)
    app = client.app
    paths = ("/mcp//", "/mcp/extra", "/mcp/foo/bar", "/mcpextra")

    async def _call(path: str, headers: list[tuple[bytes, bytes]]) -> list[dict]:
        messages: list[dict] = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": f"token={SECRET}".encode("ascii"),
            "headers": headers,
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        }
        await app(scope, receive, send)
        return messages

    def _start(messages: list[dict]) -> dict:
        return next(message for message in messages if message["type"] == "http.response.start")

    for path in paths:
        messages = await _call(path, [(b"host", b"testserver")])
        start = _start(messages)
        assert start["status"] == 401, path
        blob = b"".join(
            message.get("body", b"") for message in messages if message["type"] == "http.response.body"
        )
        assert SECRET.encode() not in blob
        for key, value in start["headers"]:
            assert key.lower() != b"location"
            assert SECRET.encode() not in value

        authed = await _call(path, [
            (b"host", b"testserver"),
            (b"authorization", f"Bearer {SECRET}".encode("ascii")),
        ])
        start = _start(authed)
        assert start["status"] == 404, path
        for key, value in start["headers"]:
            assert key.lower() != b"location"
            assert SECRET.encode() not in value
            assert b"token=" not in value

    control = await _call("/mcp//", [
        (b"host", b"testserver"),
        (b"authorization", f"Bearer {TEST_CONTROL_TOKEN}".encode("ascii")),
    ])
    assert _start(control)["status"] == 401


def test_dns_rebinding_defaults_and_env_override(monkeypatch):
    monkeypatch.delenv("MCP_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("MCP_ALLOWED_ORIGINS", raising=False)
    settings = mcp_security_settings()
    assert settings.enable_dns_rebinding_protection is True
    assert "*.onrender.com" in settings.allowed_hosts
    assert "localhost" in settings.allowed_hosts
    assert "testserver" in settings.allowed_hosts
    assert "test" in settings.allowed_hosts
    assert "https://*.onrender.com" in settings.allowed_origins
    assert _pattern_match("thetabot.onrender.com", "*.onrender.com")
    assert _pattern_match("thetabot.onrender.com:443", "*.onrender.com")
    assert not _pattern_match("onrender.com", "*.onrender.com")
    assert not _pattern_match("notonrender.com", "*.onrender.com")
    assert not _pattern_match("evil.onrender.com.attacker.test", "*.onrender.com")
    assert _pattern_match("https://thetabot.onrender.com", "https://*.onrender.com")
    assert not _pattern_match("http://thetabot.onrender.com", "https://*.onrender.com")
    assert _pattern_match("localhost:8000", "localhost:*")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "only.example")
    monkeypatch.setenv("MCP_ALLOWED_ORIGINS", "https://only.example")
    replaced = mcp_security_settings()
    assert replaced.allowed_hosts == ["only.example"]
    assert replaced.allowed_origins == ["https://only.example"]


@pytest.mark.parametrize("host", [
    "user@bot.onrender.com",
    "bot.onrender.com?x=1",
    "bot.onrender.com#frag",
    "bot.onrender.com/path",
    "bot*.onrender.com",
    "*.onrender.com",
    "bot.onrender.com ",
    " bot.onrender.com",
    "bot .onrender.com",
    "bot.onrender.com\t",
    "notonrender.com",
    "onrender.com",
    "evil.onrender.com.attacker.test",
    "bot_name.onrender.com",
    "-bot.onrender.com",
    "bot.onrender.com:abc",
    "bot.onrender.com:",
    "bot.onrender.com:0",
    "bot.onrender.com:65536",
])
def test_suffix_match_rejects_non_dns_hosts(host):
    assert _suffix_match(host, "*.onrender.com") is False
    assert _pattern_match(host, "*.onrender.com") is False
    assert _pattern_match(f"https://{host}", "https://*.onrender.com") is False


def test_suffix_match_accepts_dns_labels_and_optional_port():
    assert _suffix_match("bot.onrender.com", "*.onrender.com") is True
    assert _suffix_match("my-bot.onrender.com", "*.onrender.com") is True
    assert _suffix_match("a.b.onrender.com", "*.onrender.com") is True
    assert _suffix_match("bot.onrender.com:443", "*.onrender.com") is True
    assert _pattern_match("https://bot.onrender.com", "https://*.onrender.com") is True
    assert _pattern_match("https://bot.onrender.com:443", "https://*.onrender.com") is True
    assert _suffix_match("onrender.com", "*.onrender.com") is False


def test_suffix_hosts_do_not_grow_shared_allowlists():
    settings = mcp_security_settings()
    hosts = list(settings.allowed_hosts)
    origins = list(settings.allowed_origins)
    for i in range(40):
        host = f"h{i}.onrender.com"
        origin = f"https://h{i}.onrender.com"
        admit_transport_headers(
            {"headers": [(b"host", host.encode()), (b"origin", origin.encode())]},
            settings,
        )
        assert host in settings.allowed_hosts
        assert origin in settings.allowed_origins
        assert list(settings.allowed_hosts) == hosts
        assert list(settings.allowed_origins) == origins
    assert "h0.onrender.com" not in settings.allowed_hosts
    assert "h39.onrender.com" in settings.allowed_hosts
    admit_transport_headers(
        {"headers": [(b"host", b"evil.example"), (b"origin", b"https://evil.example")]},
        settings,
    )
    assert "evil.example" not in settings.allowed_hosts
    assert "https://evil.example" not in settings.allowed_origins
    assert list(settings.allowed_hosts) == hosts
    assert list(settings.allowed_origins) == origins


@pytest.mark.asyncio
async def test_dns_rebinding_rejects_other_hosts_and_allows_render(tmp_path, monkeypatch):
    client, *_ = _wire(tmp_path, monkeypatch, book=None)
    app = client.app

    async def _post(base_url: str, *, bearer: bool):
        headers = {"content-type": "application/json"}
        if bearer:
            headers.update(_auth())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=base_url) as http:
            return await http.post("/mcp", headers=headers, content=b"{}")

    async with app.router.lifespan_context(app):
        missing = await _post("http://evil.example", bearer=False)
        rejected = await _post("http://evil.example", bearer=True)
        allowed = await _post("http://thetabot.onrender.com", bearer=True)
    assert missing.status_code == 401
    assert SECRET not in missing.text
    assert rejected.status_code == 421
    assert SECRET not in rejected.text
    assert "location" not in {name.lower() for name in rejected.headers}
    assert allowed.status_code != 421
    assert allowed.status_code != 401
    assert SECRET not in allowed.text


@pytest.mark.asyncio
async def test_two_bot_keys_audit_their_own_ids(tmp_path, monkeypatch):
    key_b = "ops-digest"
    secret_b = "other-bot-secret-do-not-log"
    client, _deps, audit, _scanner = _wire(tmp_path, monkeypatch, book=None)
    monkeypatch.setenv("BOT_API_KEYS", f"{KEY_ID}:{SECRET},{key_b}:{secret_b}")
    app = client.app

    @asynccontextmanager
    async def _open(headers):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=headers,
        ) as http:
            async with streamable_http_client(
                "http://test/mcp", http_client=http, terminate_on_close=False,
            ) as (read, write, _session_id):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session

    async with app.router.lifespan_context(app):
        async with _open(_auth(SECRET)) as session:
            first = await session.call_tool("add_tickers", {"tickers": ["AAA"]})
        async with _open(_auth(secret_b)) as session:
            second = await session.call_tool("add_tickers", {"tickers": ["BBB"]})
    assert first.isError is False
    assert second.isError is False
    rows = [
        row for row in audit.recent(20)
        if isinstance(row.get("payload"), dict) and row["payload"].get("tool") == "add_tickers"
    ]
    actors = {row["payload"]["actor"] for row in rows}
    assert actors == {KEY_ID, key_b}
    assert {row["payload"]["transport"] for row in rows} == {"mcp"}
    blob = json.dumps(rows)
    assert SECRET not in blob
    assert secret_b not in blob
    assert ACCOUNT not in blob

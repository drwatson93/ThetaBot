"""Bot scan, hits, pause, and webhook test. Synthetic names and prices only."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from agentic.brokers.robinhood_mcp import ORDERS_HARD_DISABLED
from agentic.config import Settings
from agentic.domain.enums import AuditEventType
from agentic.domain.models import utcnow
from agentic.marketdata.quote import OptionContractQuote
from agentic.notify.trade_alerts import TradeAlerts
from agentic.services.bot_scan import _bounded_limit
from agentic.services.killswitch import KillSwitch
from agentic.services.scanner import OpportunityScanner
from agentic.store.alerts import AlertStore
from agentic.store.audit import AuditStore
from agentic.store.db import Database
from agentic.store.decisions import DecisionStore
from agentic.store.entry_decisions import EntryDecisionStore
from agentic.store.positions import PositionStore
from agentic.store.signals import SignalStore
from agentic.web.app import WebDeps, create_app
from tests.fakes import OrderStore

KEY_ID = "grok-scanner"
SECRET = "bot-secret-do-not-log"
ACCOUNT = "RH-ACCOUNT-DO-NOT-LEAK"
WEBHOOK_URL = "https://alerts.example.test/bot-webhook-do-not-echo"
HEADER_VALUE = "header-do-not-echo"
VIEWER_USER = "viewer"
VIEWER_PASS = "test-viewer-password-ok"


def _auth(secret: str = SECRET) -> dict:
    return {"Authorization": f"Bearer {secret}"}


def _keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key)
            yield from _keys(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _keys(value)


def _assert_no_account(response, account: str = ACCOUNT) -> None:
    assert account not in response.text
    assert SECRET not in response.text
    for key in _keys(response.json()):
        assert key.casefold() not in {"account_number", "account"}


def _quote(underlying: str) -> OptionContractQuote:
    exp = utcnow().date() + timedelta(days=30)
    occ = f"{underlying}{exp:%y%m%d}P{int(round(40 * 1000)):08d}"
    quote = OptionContractQuote(
        occ_symbol=occ, underlying=underlying, option_id=None, option_type="put",
        strike=40.0, expiration=exp, bid=1.40, ask=1.50, mark=1.45,
        delta=-0.25, iv=0.35, open_interest=400, volume=80,
    )
    quote.as_of = utcnow() - timedelta(seconds=1)
    return quote


class _Book:
    def __init__(self):
        self.writes: list[str] = []
        self.reads: list[str] = []

    async def get_buying_power(self) -> float:
        self.reads.append("buying_power")
        return 10_000.0

    async def get_account_value(self) -> float:
        self.reads.append("account_value")
        return 200_000.0

    async def get_open_positions(self):
        self.reads.append("positions")
        return []

    async def get_equity_positions(self):
        self.reads.append("equity")
        return []

    def _refuse(self, name: str):
        self.writes.append(name)
        raise AssertionError(name)

    async def submit_open_order(self, order):
        self._refuse("submit_open_order")

    async def submit_close_order(self, order):
        self._refuse("submit_close_order")

    async def submit_equity_order(self, **kwargs):
        self._refuse("submit_equity_order")

    async def cancel_order(self, order):
        self._refuse("cancel_order")


class _Chain:
    def __init__(self, quote):
        self._quote = quote

    async def get_quote(self, position):
        return None

    async def get_chain(self, underlying: str):
        return [self._quote] if underlying == self._quote.underlying else []

    async def get_underlying_price(self, underlying: str):
        return 40.0

    async def get_underlying_bars(self, underlying: str, lookback_days: int = 260):
        return []


class _NoOrders:
    async def execute_open(self, decision, quote):
        raise AssertionError("scan tried to execute an order")


def _settings(**extra) -> Settings:
    entry = {"enabled": True, "watchlist": ["ZZZ"]}
    entry.update(extra.pop("entry", {}))
    return Settings(
        broker="paper",
        market_data="paper",
        robinhood={"account_number": ACCOUNT},
        entry=entry,
        **extra,
    )


def _wire(tmp_path, monkeypatch, *, scanner=None, book=None, quote=None):
    monkeypatch.setenv("BOT_API_KEYS", f"{KEY_ID}:{SECRET}")
    monkeypatch.setattr("agentic.config.OVERLAY_PATH", tmp_path / "overlay.yaml")
    db = Database(tmp_path / "scan.db")
    audit = AuditStore(db)
    killswitch = KillSwitch(db, audit)
    settings = _settings()
    if scanner is None and book is not None:
        transport = TradeAlerts(db, audit, settings, background=False)
        scanner = OpportunityScanner(
            settings, book, _Chain(quote or _quote("ZZZ")), EntryDecisionStore(db),
            _NoOrders(), audit, killswitch, alerts=AlertStore(db), trade_alerts=transport,
        )
    deps = WebDeps(
        settings=settings if scanner is None else scanner.settings,
        signals=SignalStore(db),
        killswitch=killswitch,
        approval_gate=None,
        audit=audit,
        positions=PositionStore(db),
        orders=OrderStore(db),
        decisions=DecisionStore(db),
        scanner=scanner,
        trade_alerts=getattr(scanner, "trade_alerts", None) if scanner is not None else None,
    )
    return TestClient(create_app(deps)), deps, audit, scanner


def _close_window(monkeypatch) -> None:
    monkeypatch.setattr("agentic.services.scanner.is_market_hours", lambda *a, **k: True)
    monkeypatch.setattr("agentic.services.scanner.is_order_window", lambda *a, **k: False)


def test_run_scan_outside_window_skips_and_audits(tmp_path, monkeypatch):
    _close_window(monkeypatch)
    book = _Book()
    client, _deps, audit, scanner = _wire(tmp_path, monkeypatch, book=book)
    response = client.post("/api/bot/run_scan", json={}, headers=_auth(), auth=None)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "skipped"
    assert body["reason"] == "outside_window"
    assert body["alerts_sent"] == 0
    assert body["alerts_inserted"] == 0
    runs = scanner.alerts.runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "skipped"
    assert runs[0]["reason"] == "outside_window"
    assert book.reads == [] and book.writes == []
    row = audit.latest(AuditEventType.SCAN_REQUEST)
    assert row["payload"]["actor"] == KEY_ID
    assert row["payload"]["force"] is False
    assert row["payload"]["status"] == "skipped"
    assert row["source"] == f"bot:{KEY_ID}"
    blob = json.dumps(row)
    assert SECRET not in blob
    assert ACCOUNT not in blob
    _assert_no_account(response)


def test_second_scan_inside_gap_is_429(tmp_path, monkeypatch):
    _close_window(monkeypatch)
    client, _deps, audit, _scanner = _wire(tmp_path, monkeypatch, book=_Book())
    first = client.post("/api/bot/run_scan", json={}, headers=_auth(), auth=None)
    assert first.status_code == 200, first.text
    second = client.post("/api/bot/run_scan", json={"force": False}, headers=_auth(), auth=None)
    assert second.status_code == 429, second.text
    assert "too soon" in second.json()["error"]
    retry = int(second.headers["retry-after"])
    assert 1 <= retry <= 300
    assert SECRET not in second.text and ACCOUNT not in second.text
    row = audit.latest(AuditEventType.SCAN_REQUEST)
    assert row["payload"]["status"] == "rate_limited"
    assert row["payload"]["actor"] == KEY_ID
    assert SECRET not in json.dumps(row)


@pytest.mark.asyncio
async def test_concurrent_run_scan_is_409(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_API_KEYS", f"{KEY_ID}:{SECRET}")
    db = Database(tmp_path / "scan.db")
    audit = AuditStore(db)
    killswitch = KillSwitch(db, audit)

    class _Blocking:
        def __init__(self):
            self.alerts = AlertStore(db)
            self.last_skips = []
            self.last_error = None
            self.last_quotes = {}
            self.last_scan_at = None
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def run_once(self, force: bool = False):
            self.started.set()
            await self.release.wait()
            now = utcnow()
            self.last_scan_at = now
            self.alerts.record_run(status="ok", reason=None, alerts_sent=0, scanned_at=now)
            return 0

    scanner = _Blocking()
    deps = WebDeps(
        settings=_settings(),
        signals=SignalStore(db),
        killswitch=killswitch,
        approval_gate=None,
        audit=audit,
        positions=PositionStore(db),
        orders=OrderStore(db),
        decisions=DecisionStore(db),
        scanner=scanner,
    )
    app = create_app(deps)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        first = asyncio.create_task(http.post("/api/bot/run_scan", json={}, headers=_auth()))
        await asyncio.wait_for(scanner.started.wait(), timeout=5)
        second = await asyncio.wait_for(
            http.post("/api/bot/run_scan", json={"force": True}, headers=_auth()),
            timeout=5,
        )
        assert second.status_code == 409, second.text
        assert second.json()["error"] == "scan already running"
        assert SECRET not in second.text and ACCOUNT not in second.text
        scanner.release.set()
        first_response = await asyncio.wait_for(first, timeout=5)
    assert first_response.status_code == 200, first_response.text
    assert first_response.json()["status"] == "ok"


def test_pause_then_forced_scan_leaves_alert_pending(tmp_path, monkeypatch):
    monkeypatch.setattr("agentic.services.scanner.is_market_hours", lambda *a, **k: False)
    monkeypatch.setattr("agentic.services.scanner.is_order_window", lambda *a, **k: False)
    sent: list[dict] = []

    def _capture(url, payload, timeout=3.0):
        sent.append(payload)

    monkeypatch.setenv("TRADE_ALERT_URL", WEBHOOK_URL)
    monkeypatch.setattr("agentic.notify.trade_alerts._http_post", _capture)
    book = _Book()
    client, _deps, audit, scanner = _wire(tmp_path, monkeypatch, book=book, quote=_quote("ZZZ"))
    paused = client.post(
        "/api/bot/pause_scanner",
        json={"reason": "bot pause"},
        headers=_auth(),
        auth=None,
    )
    assert paused.status_code == 200, paused.text
    assert paused.json() == {"paused": True, "reason": "bot pause"}
    row = audit.latest(AuditEventType.KILLSWITCH)
    assert row["source"] == f"bot:{KEY_ID}"
    assert row["payload"]["paused"] is True
    assert SECRET not in json.dumps(row)

    forced = client.post(
        "/api/bot/run_scan", json={"force": True}, headers=_auth(), auth=None,
    )
    assert forced.status_code == 200, forced.text
    body = forced.json()
    assert body["status"] == "ok"
    assert body["alerts_sent"] == 0
    assert body["alerts_inserted"] >= 1
    assert WEBHOOK_URL not in forced.text
    assert sent == []
    assert book.writes == []
    hits = client.get("/api/bot/hits", headers=_auth(), auth=None)
    assert hits.status_code == 200, hits.text
    listed = hits.json()["hits"]
    assert listed and listed[0]["id"]
    assert listed[0]["delivery_status"] == "pending"
    assert listed[0]["underlying"] == "ZZZ"
    stored = scanner.alerts.all()
    assert len(stored) == 1 and stored[0]["delivery_status"] == "pending"
    _assert_no_account(forced)
    _assert_no_account(hits)


def test_bot_resume_of_bot_pause_and_refusal_of_owner_and_safety(tmp_path, monkeypatch):
    client, deps, audit, _scanner = _wire(tmp_path, monkeypatch, book=_Book())
    deps.killswitch.pause("auto-trip: 3 consecutive broker errors")
    safety = client.post("/api/bot/resume_scanner", json={}, headers=_auth(), auth=None)
    assert safety.status_code == 409, safety.text
    assert safety.json()["error"] == "pause owned by safety; needs Mario"
    assert deps.killswitch.is_paused()
    stolen = client.post(
        "/api/bot/pause_scanner", json={"reason": "bot wants it"}, headers=_auth(), auth=None,
    )
    assert stolen.status_code == 200
    assert stolen.json()["reason"].startswith("auto-trip")
    assert audit.latest(AuditEventType.KILLSWITCH)["source"] != f"bot:{KEY_ID}"

    deps.killswitch.resume("mario")
    deps.killswitch.pause("manual")
    owner = client.post("/api/bot/resume_scanner", json={}, headers=_auth(), auth=None)
    assert owner.status_code == 409, owner.text
    assert owner.json()["error"] == "pause owned by owner; needs Mario"
    assert deps.killswitch.is_paused()
    assert SECRET not in owner.text

    deps.killswitch.resume("mario")
    paused = client.post(
        "/api/bot/pause_scanner", json={"reason": "bot pause"}, headers=_auth(), auth=None,
    )
    assert paused.status_code == 200
    assert audit.latest(AuditEventType.KILLSWITCH)["source"] == f"bot:{KEY_ID}"
    resumed = client.post(
        "/api/bot/resume_scanner", json={"reason": "bot resume"}, headers=_auth(), auth=None,
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["paused"] is False
    assert deps.killswitch.is_paused() is False
    _assert_no_account(resumed)


def test_list_hits_returns_id_and_unknown_is_404(tmp_path, monkeypatch):
    client, deps, _audit, _scanner = _wire(tmp_path, monkeypatch, book=_Book())
    store = AlertStore(deps.killswitch.db)
    alert_id = store.insert_if_new({
        "dedup_key": "CSP:ZZZ:ZZZ261218P00040000",
        "kind": "CSP",
        "underlying": "ZZZ",
        "occ_symbol": "ZZZ261218P00040000",
        "strike": 40.0,
        "expiration": "2026-12-18",
        "contracts": 1,
        "premium": 1.45,
        "bid": 1.40,
        "ask": 1.50,
    })
    assert alert_id
    store.mark_taken(
        alert_id, fill_price=1.40, taken_at=utcnow().isoformat(), late=True, partial=False,
    )
    listed = client.get("/api/bot/hits", headers=_auth(), auth=None)
    assert listed.status_code == 200, listed.text
    assert listed.json()["hits"][0]["id"] == alert_id
    assert listed.json()["hits"][0]["status"] == "taken"
    assert listed.json()["hits"][0]["late"] is True
    filtered = client.get("/api/bot/hits?status=new", headers=_auth(), auth=None)
    assert filtered.status_code == 200
    assert filtered.json()["hits"] == []
    one = client.get(f"/api/bot/hits/{alert_id}", headers=_auth(), auth=None)
    assert one.status_code == 200
    assert one.json()["id"] == alert_id
    assert "fill_price" not in one.json()
    missing = client.get("/api/bot/hits/does-not-exist", headers=_auth(), auth=None)
    assert missing.status_code == 404
    bad = client.get("/api/bot/hits?status=nope", headers=_auth(), auth=None)
    assert bad.status_code == 400
    wide = client.get("/api/bot/hits?limit=10000", headers=_auth(), auth=None)
    assert wide.status_code == 200
    assert _bounded_limit(10000) == 200
    tiny = client.get("/api/bot/hits?limit=0", headers=_auth(), auth=None)
    assert tiny.status_code == 400
    for response in (listed, one, missing, bad, wide):
        _assert_no_account(response)


def test_new_bot_responses_have_no_account_field(tmp_path, monkeypatch):
    _close_window(monkeypatch)

    async def _send(self):
        return {"ok": False, "error": f"down {WEBHOOK_URL} {HEADER_VALUE}"}

    monkeypatch.setenv("TRADE_ALERT_URL", WEBHOOK_URL)
    monkeypatch.setenv("TRADE_ALERT_HEADER_NAME", "X-Test-Key")
    monkeypatch.setenv("TRADE_ALERT_HEADER_VALUE", HEADER_VALUE)
    monkeypatch.setattr("agentic.notify.trade_alerts.TradeAlerts.send_test", _send)
    client, deps, _audit, _scanner = _wire(tmp_path, monkeypatch, book=_Book())
    deps.trade_alerts = TradeAlerts(deps.killswitch.db, deps.audit, deps.settings, background=False)
    responses = [
        client.post("/api/bot/pause_scanner", json={}, headers=_auth(), auth=None),
        client.post("/api/bot/resume_scanner", json={}, headers=_auth(), auth=None),
        client.post("/api/bot/run_scan", json={}, headers=_auth(), auth=None),
        client.post("/api/bot/run_scan", json={}, headers=_auth(), auth=None),
        client.get("/api/bot/scan_status", headers=_auth(), auth=None),
        client.get("/api/bot/hits", headers=_auth(), auth=None),
        client.get("/api/bot/hits/missing", headers=_auth(), auth=None),
        client.post("/api/bot/test_webhook", headers=_auth(), auth=None),
        client.get("/api/bot/health", headers=_auth(), auth=None),
    ]
    assert [item.status_code for item in responses] == [
        200, 200, 200, 429, 200, 200, 404, 200, 200,
    ]
    for response in responses:
        _assert_no_account(response)
    webhook = responses[-2].json()
    assert webhook["ok"] is False
    assert WEBHOOK_URL not in responses[-2].text
    assert HEADER_VALUE not in responses[-2].text
    assert "X-Test-Key" not in responses[-2].text
    health = responses[-1].json()
    assert health["orders_hard_disabled"] is True
    assert health["orders_hard_disabled"] is ORDERS_HARD_DISABLED


def test_get_health_keeps_public_health_and_the_order_lock(tmp_path, monkeypatch):
    client, _deps, _audit, _scanner = _wire(tmp_path, monkeypatch, book=_Book())
    public = client.get("/health")
    assert public.status_code == 200
    assert public.json()["orders_hard_disabled"] is True
    locked = client.get("/api/bot/health", auth=None)
    assert locked.status_code == 401
    authed = client.get("/api/bot/health", headers=_auth(), auth=None)
    assert authed.status_code == 200, authed.text
    assert authed.json()["orders_hard_disabled"] is True
    assert authed.json()["status"] == "ok"
    _assert_no_account(authed)
    status = client.get("/api/bot/scan_status", headers=_auth(), auth=None)
    assert status.status_code == 200, status.text
    body = status.json()
    assert body["orders_hard_disabled"] is True
    assert body["enabled"] is True
    assert body["paused"] is False
    assert body["watchlist_count"] == 1
    assert "account_number" not in body
    _assert_no_account(status)


def test_webhook_test_never_returns_url_or_header(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADE_ALERT_URL", WEBHOOK_URL)
    monkeypatch.setenv("TRADE_ALERT_HEADER_NAME", "X-Test-Key")
    monkeypatch.setenv("TRADE_ALERT_HEADER_VALUE", HEADER_VALUE)

    def _deliver(url, payload):
        return False, f"post failed for {url} with {HEADER_VALUE}"

    monkeypatch.setattr("agentic.notify.trade_alerts._deliver", _deliver)
    client, deps, _audit, _scanner = _wire(tmp_path, monkeypatch, book=_Book())
    deps.trade_alerts = TradeAlerts(deps.killswitch.db, deps.audit, deps.settings, background=False)
    response = client.post("/api/bot/test_webhook", headers=_auth(), auth=None)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is False
    assert body["error"]
    assert WEBHOOK_URL not in response.text
    assert HEADER_VALUE not in response.text
    assert WEBHOOK_URL.casefold() not in response.text.casefold()
    alerts = body["alerts"]
    assert set(alerts) == {"mode", "webhook_configured", "last_sent_at", "last_status"}
    assert alerts["webhook_configured"] is True
    _assert_no_account(response)


def test_auto_trip_under_bot_pause_blocks_resume(tmp_path, monkeypatch):
    client, deps, audit, _scanner = _wire(tmp_path, monkeypatch)
    deps.killswitch.auto_trip_threshold = 3
    paused = client.post(
        "/api/bot/pause_scanner",
        json={"reason": "bot pause"},
        headers=_auth(),
        auth=None,
    )
    assert paused.status_code == 200, paused.text
    for _ in range(3):
        deps.killswitch.record_broker_error("scanner")
    row = audit.latest(AuditEventType.KILLSWITCH)
    assert row["source"] == "killswitch"
    assert str(row["payload"]["reason"]).startswith("auto-trip:")
    resumed = client.post("/api/bot/resume_scanner", json={}, headers=_auth(), auth=None)
    assert resumed.status_code == 409, resumed.text
    assert resumed.json()["error"] == "pause owned by safety; needs Mario"
    assert deps.killswitch.is_paused() is True


def test_scan_status_hides_broker_text_in_last_error(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADE_ALERT_URL", WEBHOOK_URL)
    monkeypatch.setenv("TRADE_ALERT_HEADER_VALUE", HEADER_VALUE)
    client, deps, _audit, scanner = _wire(tmp_path, monkeypatch, book=_Book())
    scanner.last_error = "TimeoutError"
    clean = client.get("/api/bot/scan_status", headers=_auth(), auth=None)
    assert clean.status_code == 200, clean.text
    assert clean.json()["last_error"] == "TimeoutError"
    balance = "88421.55"
    scanner.last_error = (
        f"TimeoutError account {ACCOUNT} balance {balance} {WEBHOOK_URL} {HEADER_VALUE}"
    )
    dirty = client.get("/api/bot/scan_status", headers=_auth(), auth=None)
    assert dirty.status_code == 200, dirty.text
    assert dirty.json()["last_error"] is None
    assert ACCOUNT not in dirty.text
    assert balance not in dirty.text
    assert WEBHOOK_URL not in dirty.text
    assert HEADER_VALUE not in dirty.text
    _assert_no_account(dirty)


def test_scan_gap_holds_when_the_audit_write_fails(tmp_path, monkeypatch):
    _close_window(monkeypatch)
    client, _deps, audit, _scanner = _wire(tmp_path, monkeypatch, book=_Book())
    client = TestClient(client.app, raise_server_exceptions=False)
    real = audit.record

    def record(event_type, payload=None, **kwargs):
        if event_type == AuditEventType.SCAN_REQUEST:
            raise RuntimeError("audit down")
        return real(event_type, payload, **kwargs)

    monkeypatch.setattr(audit, "record", record)
    first = client.post("/api/bot/run_scan", json={}, headers=_auth(), auth=None)
    assert first.status_code == 500, first.text
    assert SECRET not in first.text
    second = client.post("/api/bot/run_scan", json={}, headers=_auth(), auth=None)
    assert second.status_code == 429, second.text
    assert "too soon" in second.json()["error"]


def test_unreadable_pause_row_refuses_bot_resume(tmp_path, monkeypatch):
    client, deps, audit, _scanner = _wire(tmp_path, monkeypatch)
    deps.killswitch.pause("bot pause", source=f"bot:{KEY_ID}")

    def bad_row(*_args, **_kwargs):
        return {"payload": "not-a-dict", "source": f"bot:{KEY_ID}"}

    monkeypatch.setattr(audit, "latest", bad_row)
    refused = client.post("/api/bot/resume_scanner", json={}, headers=_auth(), auth=None)
    assert refused.status_code == 409, refused.text
    assert deps.killswitch.is_paused() is True

    def explode(*_args, **_kwargs):
        raise json.JSONDecodeError("bad", "x", 0)

    monkeypatch.setattr(audit, "latest", explode)
    again = client.post("/api/bot/resume_scanner", json={}, headers=_auth(), auth=None)
    assert again.status_code == 409, again.text
    assert deps.killswitch.is_paused() is True
    assert SECRET not in again.text


def test_bot_pause_rejects_a_safety_reason(tmp_path, monkeypatch):
    client, deps, _audit, _scanner = _wire(tmp_path, monkeypatch)
    for reason in ("auto-trip: 1 consecutive broker errors", "broker degraded", "safety stop"):
        denied = client.post(
            "/api/bot/pause_scanner",
            json={"reason": reason},
            headers=_auth(),
            auth=None,
        )
        assert denied.status_code == 400, denied.text
        assert deps.killswitch.is_paused() is False
    allowed = client.post(
        "/api/bot/pause_scanner",
        json={"reason": "bot pause"},
        headers=_auth(),
        auth=None,
    )
    assert allowed.status_code == 200, allowed.text


def test_pause_token_takes_a_bot_pause(tmp_path, monkeypatch):
    from agentic.web import control as control_mod

    control_mod._pause_fail_times.clear()
    monkeypatch.setenv("PAUSE_TOKEN", "test-pause-token-ok-long")
    client, deps, audit, _scanner = _wire(tmp_path, monkeypatch)
    paused = client.post(
        "/api/bot/pause_scanner",
        json={"reason": "bot pause"},
        headers=_auth(),
        auth=None,
    )
    assert paused.status_code == 200, paused.text
    taken = client.post(
        "/control/pause-only",
        params={"token": "test-pause-token-ok-long", "reason": "monitor"},
        auth=None,
    )
    assert taken.status_code == 200, taken.text
    assert taken.json()["reason"] == "monitor"
    assert audit.latest(AuditEventType.KILLSWITCH)["source"] == "pause_token"
    resumed = client.post("/api/bot/resume_scanner", json={}, headers=_auth(), auth=None)
    assert resumed.status_code == 409, resumed.text
    assert resumed.json()["error"] == "pause owned by owner; needs Mario"
    assert deps.killswitch.is_paused() is True


def test_viewer_cannot_pause_with_basic(tmp_path, monkeypatch):
    monkeypatch.setenv("VIEWER_USER", VIEWER_USER)
    monkeypatch.setenv("VIEWER_PASSWORD", VIEWER_PASS)
    client, _deps, _audit, _scanner = _wire(tmp_path, monkeypatch, book=_Book())
    denied = client.post(
        "/api/bot/pause_scanner",
        json={},
        auth=(VIEWER_USER, VIEWER_PASS),
    )
    assert denied.status_code == 403

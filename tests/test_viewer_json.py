"""Viewer Basic auth still reads the ops JSON. There is no HTML page."""
from __future__ import annotations

from fastapi.testclient import TestClient

from agentic.config import Settings
from agentic.services.killswitch import KillSwitch
from agentic.store.audit import AuditStore
from agentic.store.db import Database
from agentic.store.decisions import DecisionStore
from tests.fakes import OrderStore
from agentic.store.positions import PositionStore
from agentic.store.signals import SignalStore
from agentic.web.app import WebDeps, create_app

VIEWER = ("viewer", "test-viewer-password-ok")
OWNER = ("admin", "test-dashboard-password-ok")

# Top-level keys these routes return today. The ops checks depend on them.
_JSON = {
    "/api/ops": {
        "paused", "pause_reason", "broker", "killswitch", "loops", "sync",
        "scan", "last_error", "tv_health", "alerts",
    },
    "/api/scan-status": {
        "enabled", "market_open", "paused", "last_scan_at", "watchlist",
        "feed", "last_skips", "last_error",
    },
    "/api/alerts": {"alerts"},
    "/api/audit?limit=50": {"events"},
    "/api/positions": {"positions", "error", "plan", "profit_pct"},
    "/api/decisions": {"decisions"},
}

_SCANNER_KEYS = {"up", "last_scan_at", "last_status", "age_seconds", "window_seconds"}


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("VIEWER_USER", VIEWER[0])
    monkeypatch.setenv("VIEWER_PASSWORD", VIEWER[1])
    db = Database(tmp_path / "viewer.db")
    audit = AuditStore(db)
    deps = WebDeps(
        settings=Settings(mode="paper"),
        signals=SignalStore(db),
        killswitch=KillSwitch(db, audit),
        approval_gate=None,
        audit=audit,
        positions=PositionStore(db),
        orders=OrderStore(db),
        decisions=DecisionStore(db),
        practice={
            "execution_broker": "paper",
            "market_data": "paper",
            "robinhood_connected": False,
            "practice": True,
        },
    )
    return TestClient(create_app(deps))


def test_health_stays_public_with_the_ops_fields(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    response = client.get("/health", auth=None)
    assert response.status_code == 200
    body = response.json()
    assert body["orders_hard_disabled"] is True
    assert body["orders_possible"] is False
    assert body["real_orders"] == "HARD DISABLED in code"
    assert body["paused"] is False
    assert body["robinhood_connected"] is False
    assert "feed_age_seconds" in body
    assert set(body["scanner"]) == _SCANNER_KEYS


def test_viewer_json_reads_and_anonymous_is_401(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    for path, keys in _JSON.items():
        anon = client.get(path, auth=None)
        assert anon.status_code == 401, path
        viewer = client.get(path, auth=VIEWER)
        assert viewer.status_code == 200, path
        assert set(viewer.json()) == keys, path
        owner = client.get(path, auth=OWNER)
        assert owner.status_code == 200, path
        assert set(owner.json()) == keys, path


def test_html_routes_are_gone_and_viewer_writes_stay_403(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    for path in ("/", "/dashboard", "/calculator", "/rules"):
        assert client.get(path, auth=None).status_code == 404
        assert client.get(path, auth=VIEWER).status_code == 404
        assert client.get(path, auth=OWNER).status_code == 404
    assert client.post("/control/pause", auth=VIEWER).status_code == 403
    assert client.post("/api/config", json={}, auth=VIEWER).status_code == 403
    assert client.post("/api/screen", json={}, auth=VIEWER).status_code == 403

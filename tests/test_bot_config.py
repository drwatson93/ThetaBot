"""Bot config API: bearer auth, watchlist, criteria bounds, rules, audit actor."""
from __future__ import annotations

import json

import pytest
import yaml
from fastapi.testclient import TestClient

from agentic.config import (
    DEFAULT_EXAMPLE_PATH, REPO_ROOT, Settings, load_config, load_overlay, save_overlay,
)
from agentic.domain.enums import AuditEventType
from agentic.entry.risk import RiskSizer
from agentic.services.bot_config import BotError, assert_current_values_fit
from agentic.services.killswitch import KillSwitch
from agentic.store.audit import AuditStore
from agentic.store.db import Database
from agentic.store.decisions import DecisionStore
from agentic.store.positions import PositionStore
from agentic.store.signals import SignalStore
from agentic.web.app import WebDeps, create_app
from agentic.web.settings import rules_signature
from tests.conftest import TEST_CONTROL_TOKEN
from tests.fakes import OrderStore

KEY_ID = "grok-scanner"
SECRET = "bot-secret-do-not-log"
ACCOUNT = "RH-ACCOUNT-DO-NOT-LEAK"
VIEWER_USER = "viewer"
VIEWER_PASS = "test-viewer-password-ok"


def _rules():
    from agentic.config import RuleConfig
    return [
        RuleConfig(name="profit-target", rule_type="PROFIT_TARGET", enabled=True,
                   requires_approval=False, params={"profit_pct": 0.5}),
        RuleConfig(name="stop-loss", rule_type="STOP_LOSS", enabled=True,
                   requires_approval=False, params={"loss_mult": 2.0, "delta_stop": 0.5}),
        RuleConfig(name="tv-signal", rule_type="SIGNAL", enabled=True,
                   requires_approval=True, params={"match": "underlying"}),
    ]


def _client(tmp_path, monkeypatch, *, keys: str | None = f"{KEY_ID}:{SECRET}"):
    monkeypatch.setattr("agentic.config.OVERLAY_PATH", tmp_path / "overlay.yaml")
    if keys is None:
        monkeypatch.delenv("BOT_API_KEYS", raising=False)
    else:
        monkeypatch.setenv("BOT_API_KEYS", keys)
    db = Database(tmp_path / "bot.db")
    audit = AuditStore(db)
    settings = Settings(
        broker="paper", market_data="paper", rules=_rules(),
        robinhood={"account_number": ACCOUNT},
    )
    deps = WebDeps(
        settings=settings,
        signals=SignalStore(db),
        killswitch=KillSwitch(db, audit),
        approval_gate=None,
        audit=audit,
        positions=PositionStore(db),
        orders=OrderStore(db),
        decisions=DecisionStore(db),
    )
    return TestClient(create_app(deps)), settings, audit


def _auth(secret: str = SECRET) -> dict:
    return {"Authorization": f"Bearer {secret}"}


def _body(response) -> str:
    return response.text


def test_shipped_settings_fit_bot_bounds():
    assert_current_values_fit(Settings())
    for path in (DEFAULT_EXAMPLE_PATH, REPO_ROOT / "config.render.example.yaml"):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert_current_values_fit(Settings.model_validate(data))


def test_add_then_list_watchlist(tmp_path, monkeypatch):
    client, settings, _audit = _client(tmp_path, monkeypatch)
    added = client.post(
        "/api/bot/add_tickers",
        json={"tickers": ["msft"]},
        headers=_auth(),
        auth=None,
    )
    assert added.status_code == 200, added.text
    assert added.json()["tickers"] == ["MSFT"]
    assert ACCOUNT not in _body(added)
    assert SECRET not in _body(added)
    listed = client.get("/api/bot/watchlist", headers=_auth(), auth=None)
    assert listed.status_code == 200
    assert listed.json() == {
        "tickers": ["MSFT"],
        "per_ticker": {},
        "tiers": {},
        "count": 1,
    }
    assert settings.entry.watchlist == ["MSFT"]
    again = client.post(
        "/api/bot/add_tickers",
        json={"tickers": ["MSFT"]},
        headers=_auth(),
        auth=None,
    )
    assert again.json()["tickers"] == ["MSFT"]
    assert again.json()["count"] == 1


def test_update_criteria_rejects_delta_and_leaves_overlay(tmp_path, monkeypatch):
    client, settings, audit = _client(tmp_path, monkeypatch)
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("entry:\n  criteria:\n    delta_max: 0.3\n", encoding="utf-8")
    before = overlay.read_bytes()
    original = settings.entry.criteria.delta_max
    rejected = client.post(
        "/api/bot/criteria",
        json={"criteria": {"delta_max": 0.9}},
        headers=_auth(),
        auth=None,
    )
    assert rejected.status_code == 400
    assert overlay.read_bytes() == before
    assert settings.entry.criteria.delta_max == original
    assert audit.latest(AuditEventType.CONFIG_EDIT) is None
    unknown = client.post(
        "/api/bot/criteria",
        json={"criteria": {"not_a_field": 1}},
        headers=_auth(),
        auth=None,
    )
    assert unknown.status_code == 400
    assert overlay.read_bytes() == before


def test_config_edit_actor_is_key_id_and_secret_is_absent(tmp_path, monkeypatch):
    client, settings, audit = _client(tmp_path, monkeypatch)
    sizer = RiskSizer(settings.entry.sizing)
    saved = client.post(
        "/api/bot/criteria",
        json={"criteria": {"delta_max": 0.22}, "sizing": {"max_position_size_pct": 0.12}},
        headers=_auth(),
        auth=None,
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["ok"] is True
    assert body["values"]["entry.criteria.delta_max"] == {"old": 0.3, "new": 0.22}
    assert sizer.sizing.max_position_size_pct == 0.12
    assert settings.entry.criteria.delta_max == 0.22
    row = audit.latest(AuditEventType.CONFIG_EDIT)
    assert row["payload"]["actor"] == KEY_ID
    assert row["payload"]["transport"] == "rest"
    assert row["payload"]["tool"] == "update_criteria"
    assert row["source"] == f"bot:{KEY_ID}"
    blob = json.dumps(row)
    assert SECRET not in blob
    assert ACCOUNT not in blob
    assert SECRET not in _body(saved)
    listed = client.get("/api/bot/audit", headers=_auth(), auth=None)
    assert listed.status_code == 200
    assert listed.json()["events"][0]["payload"]["actor"] == KEY_ID
    assert SECRET not in _body(listed)
    assert ACCOUNT not in _body(listed)
    criteria = client.get("/api/bot/criteria", headers=_auth(), auth=None)
    assert criteria.status_code == 200
    assert criteria.json()["criteria"]["delta_max"] == 0.22
    assert "account_number" not in criteria.json()
    assert ACCOUNT not in _body(criteria)


def test_remove_tickers_drops_per_ticker(tmp_path, monkeypatch):
    client, settings, _audit = _client(tmp_path, monkeypatch)
    added = client.post(
        "/api/bot/add_tickers",
        json={"tickers": ["ko", "msft"], "per_ticker": {"KO": {"delta_max": 0.22}}},
        headers=_auth(),
        auth=None,
    )
    assert added.status_code == 200, added.text
    assert added.json()["per_ticker"]["KO"]["delta_max"] == 0.22
    removed = client.post(
        "/api/bot/remove_tickers",
        json={"tickers": ["KO"]},
        headers=_auth(),
        auth=None,
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["tickers"] == ["MSFT"]
    assert "KO" not in removed.json()["per_ticker"]
    assert "KO" not in settings.entry.per_ticker
    saved = load_overlay()
    assert "KO" not in saved["entry"].get("per_ticker", {})
    assert saved["entry"]["watchlist"] == ["MSFT"]


def test_remove_tombstone_drops_base_per_ticker(tmp_path, monkeypatch):
    base = tmp_path / "base.yaml"
    base.write_text(
        "entry:\n  watchlist: [KO]\n  per_ticker:\n    KO:\n      delta_max: 0.22\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("THETABOT_CONFIG", str(base))
    monkeypatch.setenv("BOT_API_KEYS", f"{KEY_ID}:{SECRET}")
    monkeypatch.setattr("agentic.config.OVERLAY_PATH", tmp_path / "overlay.yaml")
    settings = load_config(base)
    assert settings.entry.per_ticker["KO"]["delta_max"] == 0.22
    db = Database(tmp_path / "bot.db")
    audit = AuditStore(db)
    deps = WebDeps(
        settings=settings,
        signals=SignalStore(db),
        killswitch=KillSwitch(db, audit),
        approval_gate=None,
        audit=audit,
        positions=PositionStore(db),
        orders=OrderStore(db),
        decisions=DecisionStore(db),
    )
    client = TestClient(create_app(deps))
    removed = client.post(
        "/api/bot/remove_tickers", json={"tickers": ["ko"]}, headers=_auth(), auth=None,
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["tickers"] == []
    assert "KO" not in removed.json()["per_ticker"]
    reloaded = load_config(base)
    assert reloaded.entry.watchlist == []
    assert "KO" not in reloaded.entry.per_ticker


def test_bad_or_missing_bearer_is_401(tmp_path, monkeypatch):
    client, _settings, _audit = _client(tmp_path, monkeypatch)
    missing = client.get("/api/bot/watchlist", auth=None)
    assert missing.status_code == 401
    bad = client.get("/api/bot/watchlist", headers=_auth("nope"), auth=None)
    assert bad.status_code == 401
    query = client.post(
        f"/api/bot/add_tickers?token={SECRET}",
        json={"tickers": ["MSFT"]},
        auth=None,
    )
    assert query.status_code == 401
    control_query = client.post(
        f"/api/bot/add_tickers?token={TEST_CONTROL_TOKEN}",
        json={"tickers": ["MSFT"]},
        auth=None,
    )
    assert control_query.status_code == 401


def test_unset_bot_keys_reject_control_token(tmp_path, monkeypatch):
    client, _settings, _audit = _client(tmp_path, monkeypatch, keys=None)
    rejected = client.get(
        "/api/bot/watchlist",
        headers=_auth(TEST_CONTROL_TOKEN),
        auth=None,
    )
    assert rejected.status_code == 401


def test_legacy_control_bearer_is_audited_as_key_id(tmp_path, monkeypatch):
    client, _settings, audit = _client(tmp_path, monkeypatch)
    saved = client.post(
        "/api/bot/criteria",
        json={"criteria": {"min_open_interest": 50}},
        headers=_auth(TEST_CONTROL_TOKEN),
        auth=None,
    )
    assert saved.status_code == 200, saved.text
    row = audit.latest(AuditEventType.CONFIG_EDIT)
    assert row["payload"]["actor"] == "legacy-control"
    assert TEST_CONTROL_TOKEN not in json.dumps(row)
    assert SECRET not in json.dumps(row)


def test_viewer_basic_post_is_403(tmp_path, monkeypatch):
    monkeypatch.setenv("VIEWER_USER", VIEWER_USER)
    monkeypatch.setenv("VIEWER_PASSWORD", VIEWER_PASS)
    client, settings, _audit = _client(tmp_path, monkeypatch)
    viewer = client.post(
        "/api/bot/add_tickers",
        json={"tickers": ["HACK"]},
        auth=(VIEWER_USER, VIEWER_PASS),
    )
    assert viewer.status_code == 403
    assert settings.entry.watchlist == []
    still = client.post(
        "/api/config",
        json={"entry": {"watchlist": ["HACK"]}},
        auth=(VIEWER_USER, VIEWER_PASS),
    )
    assert still.status_code == 403


def test_stale_rules_base_is_409(tmp_path, monkeypatch):
    client, settings, audit = _client(tmp_path, monkeypatch)
    overlay = tmp_path / "overlay.yaml"
    sig = rules_signature(settings.rules)
    extra = client.post(
        "/api/bot/rules",
        json={"name": "extra", "enabled": True, "rules_base": sig},
        headers=_auth(),
        auth=None,
    )
    assert extra.status_code == 400
    assert [rule.name for rule in settings.rules] == [
        "profit-target", "stop-loss", "tv-signal",
    ]
    audit.record(AuditEventType.POLL, {"noise": True}, source="system")
    settings.rules[0].params = dict(settings.rules[0].params)
    settings.rules[0].params["profit_pct"] = 0.6
    rejected = client.post(
        "/api/bot/rules",
        json={"name": "stop-loss", "enabled": False, "rules_base": sig},
        headers=_auth(),
        auth=None,
    )
    assert rejected.status_code == 409
    assert settings.rules[1].enabled is True
    assert not overlay.exists()
    fresh = rules_signature(settings.rules)
    saved = client.post(
        "/api/bot/rules",
        json={
            "name": "profit-target",
            "params": {"trailing": True, "trail_gap": 0.15},
            "rules_base": fresh,
        },
        headers=_auth(),
        auth=None,
    )
    assert saved.status_code == 200, saved.text
    assert settings.rules[0].params["trailing"] is True
    assert settings.rules[0].params["trail_gap"] == 0.15
    assert settings.rules[0].requires_approval is False
    events = client.get("/api/bot/audit", headers=_auth(), auth=None).json()["events"]
    assert events
    assert all(event["event_type"] != "POLL" for event in events)
    assert any(event["event_type"] == "CONFIG_EDIT" for event in events)


def test_per_ticker_must_fit_csp_and_covered_call(tmp_path, monkeypatch):
    client, settings, _audit = _client(tmp_path, monkeypatch)
    settings.entry.cc_criteria.delta_min = 0.30
    rejected = client.post(
        "/api/bot/add_tickers",
        json={"tickers": ["KO"], "per_ticker": {"KO": {"delta_max": 0.22}}},
        headers=_auth(),
        auth=None,
    )
    assert rejected.status_code == 400
    assert settings.entry.watchlist == []
    assert not (tmp_path / "overlay.yaml").exists()


def test_health_still_reports_orders_hard_disabled(tmp_path, monkeypatch):
    client, _settings, _audit = _client(tmp_path, monkeypatch)
    health = client.get("/health", auth=None)
    assert health.status_code == 200
    assert health.json()["orders_hard_disabled"] is True


def test_watchlist_cap_and_bad_ticker(tmp_path, monkeypatch):
    client, settings, _audit = _client(tmp_path, monkeypatch)
    names = [f"A{i:02d}" for i in range(40)]
    assert all(len(name) <= 6 for name in names)
    added = client.post(
        "/api/bot/add_tickers", json={"tickers": names}, headers=_auth(), auth=None,
    )
    assert added.status_code == 200, added.text
    overflow = client.post(
        "/api/bot/add_tickers", json={"tickers": ["ZZ"]}, headers=_auth(), auth=None,
    )
    assert overflow.status_code == 400
    assert settings.entry.watchlist == names
    bad = client.post(
        "/api/bot/add_tickers",
        json={"tickers": ["MSFT"], "per_ticker": {"MSFT": {"nope": 1}}},
        headers=_auth(),
        auth=None,
    )
    assert bad.status_code == 400
    assert "MSFT" not in settings.entry.watchlist


def test_bot_error_message_has_no_account_number():
    from agentic.services.bot_config import validate_criteria_update
    settings = Settings(robinhood={"account_number": ACCOUNT})
    with pytest.raises(BotError) as exc:
        validate_criteria_update(settings, {"criteria": {"delta_max": 0.9}})
    assert ACCOUNT not in str(exc.value)


def test_comma_inside_bot_secret_rejects_every_key(tmp_path, monkeypatch, caplog):
    """A comma is a pair separator. A broken segment must not mint a key or keep the others."""
    import logging

    from agentic.services.bot_auth import authenticate_bearer, configured_bot_keys

    secret = "good-secret-value"
    monkeypatch.setenv("BOT_API_KEYS", f"good:{secret},broken")
    with caplog.at_level(logging.WARNING):
        assert configured_bot_keys() == []
    assert secret not in caplog.text
    assert "broken" not in caplog.text
    assert authenticate_bearer(secret) is None
    client, _settings, _audit = _client(tmp_path, monkeypatch, keys=f"good:{secret},broken")
    denied = client.get("/api/bot/watchlist", headers=_auth(secret), auth=None)
    assert denied.status_code == 401
    assert secret not in denied.text


def test_two_bot_keys_and_a_trailing_comma_still_parse(monkeypatch):
    from agentic.services.bot_auth import authenticate_bearer, configured_bot_keys

    monkeypatch.setenv("BOT_API_KEYS", "alpha:alpha-secret-value,beta:beta-secret-value")
    assert [key_id for key_id, _secret in configured_bot_keys()] == ["alpha", "beta"]
    assert authenticate_bearer("beta-secret-value") == "beta"
    monkeypatch.setenv("BOT_API_KEYS", "solo:solo-secret-value,")
    assert authenticate_bearer("solo-secret-value") == "solo"


def test_legacy_control_pair_rejects_the_list(monkeypatch):
    from agentic.services.bot_auth import authenticate_bearer, configured_bot_keys

    monkeypatch.setenv(
        "BOT_API_KEYS", "legacy-control:alias-secret-value,good:good-secret-value",
    )
    assert configured_bot_keys() == []
    assert authenticate_bearer("alias-secret-value") is None
    assert authenticate_bearer("good-secret-value") is None


def test_request_id_scrubs_webhook_url_and_header(monkeypatch):
    from agentic.services.bot_auth import safe_request_id

    url = "https://alerts.example.test/hook-do-not-echo"
    header = "header-do-not-echo"
    monkeypatch.setenv("TRADE_ALERT_URL", url)
    monkeypatch.setenv("TRADE_ALERT_HEADER_VALUE", header)
    monkeypatch.setenv("BOT_API_KEYS", "grok:SuperSecretValue")
    scrubbed = safe_request_id(f"trace-{url}-{header}", "SuperSecretValue")
    assert url.casefold() not in scrubbed.casefold()
    assert header.casefold() not in scrubbed.casefold()


def test_duplicate_bot_key_id_rejects_the_list(monkeypatch):
    from agentic.services.bot_auth import configured_bot_keys

    monkeypatch.setenv("BOT_API_KEYS", "good:one-secret-value,good:two-secret-value")
    assert configured_bot_keys() == []


def test_request_id_scrubs_secrets_ignoring_case(monkeypatch):
    from agentic.services.bot_auth import safe_request_id

    monkeypatch.setenv("BOT_API_KEYS", "grok:SuperSecretValue")
    monkeypatch.setenv("CONTROL_TOKEN", "ControlTokenValue")
    scrubbed = safe_request_id("trace-SUPERSECRETVALUE-1", "SuperSecretValue")
    assert "supersecretvalue" not in scrubbed.casefold()
    assert safe_request_id("trace-1", "SuperSecretValue") == "trace-1"
    control = safe_request_id("xx-controltokenvalue-yy", "SuperSecretValue")
    assert "controltokenvalue" not in control.casefold()


def test_secret_compare_does_not_return_early_on_length():
    import inspect

    from agentic.services.bot_auth import _eq

    assert _eq("same-secret", "same-secret") is True
    assert _eq("short", "much-longer-secret") is False
    assert _eq("abc", "abd") is False
    source = inspect.getsource(_eq)
    assert "encode()" in source
    assert "len(got)" not in source


def test_tombstone_is_case_insensitive_and_nested_nulls_reload(tmp_path, monkeypatch):
    base = tmp_path / "base.yaml"
    base.write_text(
        "entry:\n"
        "  watchlist: [KO, MSFT]\n"
        "  per_ticker:\n"
        "    KO:\n"
        "      delta_max: 0.22\n"
        "    MSFT:\n"
        "      delta_max: 0.30\n"
        "      min_iv_rank: 40\n",
        encoding="utf-8",
    )
    overlay = tmp_path / "overlay.yaml"
    monkeypatch.setenv("THETABOT_CONFIG", str(base))
    monkeypatch.setattr("agentic.config.OVERLAY_PATH", overlay)
    save_overlay({
        "entry": {
            "per_ticker": {
                "ko": None,
                "MSFT": {"min_iv_rank": None},
            },
        },
    }, overlay)
    loaded = load_config(base)
    assert all(str(key).upper() != "KO" for key in loaded.entry.per_ticker)
    assert loaded.entry.per_ticker["MSFT"]["delta_max"] == 0.30
    assert loaded.entry.per_ticker["MSFT"]["min_iv_rank"] is None
    again = load_overlay(overlay)
    assert again["entry"]["per_ticker"]["ko"] is None
    assert again["entry"]["per_ticker"]["MSFT"]["min_iv_rank"] is None
    reloaded = load_config(base)
    assert all(str(key).upper() != "KO" for key in reloaded.entry.per_ticker)
    assert reloaded.entry.per_ticker["MSFT"]["min_iv_rank"] is None


def test_readd_clears_per_ticker_tombstone(tmp_path, monkeypatch):
    base = tmp_path / "base.yaml"
    base.write_text(
        "entry:\n  watchlist: [KO]\n  per_ticker:\n    KO:\n      delta_max: 0.22\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("THETABOT_CONFIG", str(base))
    monkeypatch.setenv("BOT_API_KEYS", f"{KEY_ID}:{SECRET}")
    monkeypatch.setattr("agentic.config.OVERLAY_PATH", tmp_path / "overlay.yaml")
    settings = load_config(base)
    db = Database(tmp_path / "bot.db")
    audit = AuditStore(db)
    deps = WebDeps(
        settings=settings,
        signals=SignalStore(db),
        killswitch=KillSwitch(db, audit),
        approval_gate=None,
        audit=audit,
        positions=PositionStore(db),
        orders=OrderStore(db),
        decisions=DecisionStore(db),
    )
    client = TestClient(create_app(deps))
    removed = client.post(
        "/api/bot/remove_tickers", json={"tickers": ["ko"]}, headers=_auth(), auth=None,
    )
    assert removed.status_code == 200, removed.text
    assert all(str(key).upper() != "KO" for key in load_config(base).entry.per_ticker)
    added = client.post(
        "/api/bot/add_tickers", json={"tickers": ["KO"]}, headers=_auth(), auth=None,
    )
    assert added.status_code == 200, added.text
    live = settings.entry.criteria_for("KO", settings.entry.criteria)
    assert live.delta_max == 0.22
    reloaded = load_config(base)
    assert reloaded.entry.watchlist == ["KO"]
    assert reloaded.entry.per_ticker["KO"]["delta_max"] == 0.22
    per = (load_overlay().get("entry") or {}).get("per_ticker") or {}
    assert not any(value is None and str(key).upper() == "KO" for key, value in per.items())

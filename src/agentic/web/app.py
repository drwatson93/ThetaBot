"""FastAPI app factory.

``create_app(deps)`` builds the application from a ``WebDeps`` bundle so the same wiring
is used by ``main.py`` (live) and tests (via ``fastapi.testclient``). fastapi is an
optional dependency (the ``web`` extra); importing this module requires it, but the core
service runs without it.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from starlette.types import Receive, Scope, Send

from ..config import Settings
from ..services.bot_auth import mcp_actor
from ..services.killswitch import KillSwitch
from ..store.audit import AuditStore
from ..store.decisions import DecisionStore
from ..store.entry_decisions import EntryDecisionStore
from ..store.positions import PositionStore
from ..store.signals import SignalStore
from ..store.trade_journal import TradeJournalStore
from ..store.tv_indicators import TVIndicatorStore
from .bot import make_bot_router
from .control import make_control_router
from .dashboard import make_dashboard_router
from .health import build_health
from .mcp_server import bearer_unauthorized, build_mcp
from .settings import make_settings_router
from .webhook import make_webhook_router


@dataclass
class WebDeps:
    settings: Settings
    signals: SignalStore
    killswitch: KillSwitch
    approval_gate: Any | None
    audit: AuditStore
    positions: PositionStore
    orders: Any | None
    decisions: DecisionStore
    entry_decisions: EntryDecisionStore | None = None
    scanner: Any | None = None   # OpportunityScanner (loose type to avoid an import cycle)
    trade_journal: TradeJournalStore | None = None
    tv_indicators: TVIndicatorStore | None = None
    ai_reviews: Any | None = None   # store.ai_reviews.AIReviewStore
    notifier: Any | None = None     # notify.base.Notifier (for /control/test-notify)
    entry_candidates: Any | None = None  # store.entry_candidates.EntryCandidateStore
    news: Any | None = None         # store.news.NewsStore (advisory news/catalyst channel)
    briefs: Any | None = None       # store.briefs.BriefStore (saved weekly briefs)
    practice: dict | None = None     # read-only snapshot (data source + RH connect)
    trade_alerts: Any | None = None  # notify.trade_alerts.TradeAlerts


_EXACT_MCP = frozenset({"/mcp", "/mcp/"})


def _scope_paths(scope: Scope) -> tuple[str, ...]:
    found: list[str] = []
    path = scope.get("path") or ""
    if path:
        found.append(path.split("?", 1)[0])
    raw = scope.get("raw_path") or b""
    if raw:
        text = raw.decode("latin-1", "replace").split("?", 1)[0]
        if text and text not in found:
            found.append(text)
    return tuple(found)


def _loose_mcp_path(scope: Scope) -> bool:
    """True for a /mcp-prefixed path that is not the exact mount."""
    paths = _scope_paths(scope)
    if not paths:
        return False
    if any(path.startswith("/mcp") and path not in _EXACT_MCP for path in paths):
        return True
    return False


def _authorization(scope: Scope) -> str | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == b"authorization":
            text = value.decode("latin-1").strip()
            return text or None
    return None


async def _mcp_not_found(send: Send) -> None:
    body = b'{"detail":"Not Found"}'
    await send({
        "type": "http.response.start",
        "status": 404,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": body})


class _McpMountGuard:
    """Reject non-exact /mcp paths before Starlette can redirect them.

    A slash redirect runs with no bearer check and copies the query string into
    Location. These paths return 401 when the bearer is missing, and 404 when
    it is present. Neither response has a Location header. Exact /mcp and /mcp/
    still go to the endpoint. Any Location on those responses has its query
    stripped so a token in the query string is not echoed.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if _loose_mcp_path(scope):
            if mcp_actor(_authorization(scope)) is None:
                await bearer_unauthorized(send)
                return
            await _mcp_not_found(send)
            return
        paths = _scope_paths(scope)
        if any(path.startswith("/mcp") for path in paths):
            await self.app(scope, receive, _strip_location_query(send))
            return
        await self.app(scope, receive, send)


def _strip_location_query(send: Send):
    async def _send(message: dict) -> None:
        if message["type"] == "http.response.start":
            headers = message.get("headers")
            if headers:
                cleaned = []
                for key, value in headers:
                    if key.lower() == b"location" and b"?" in value:
                        value = value.split(b"?", 1)[0]
                    cleaned.append((key, value))
                message = {**message, "headers": cleaned}
        await send(message)

    return _send


def create_app(deps: WebDeps) -> FastAPI:
    mcp_endpoint, mcp_sessions = build_mcp(deps)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # The bot MCP server shares this process, so pause, overlay, and the scan
        # gate are the same objects the REST routes use.
        async with mcp_sessions.run():
            yield

    app = FastAPI(title="AgenticRobinhood", version="0.1.0", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict:
        # 200 whenever the process is up. A closed market or an old quote is a field.
        return build_health(deps)

    app.include_router(make_webhook_router(deps))
    app.include_router(make_control_router(deps))
    app.include_router(make_settings_router(deps))
    app.include_router(make_bot_router(deps))
    app.include_router(make_dashboard_router(deps))
    # Bearer gate lives on the endpoint. Both slash forms avoid a redirect that
    # would drop the POST body. Anything else under /mcp is rejected by
    # _McpMountGuard with no redirect. CONTROL_TOKEN is not accepted here.
    app.add_route(
        "/mcp", mcp_endpoint,
        methods=["GET", "POST", "DELETE"], name="mcp", include_in_schema=False,
    )
    app.add_route(
        "/mcp/", mcp_endpoint,
        methods=["GET", "POST", "DELETE"], name="mcp-slash", include_in_schema=False,
    )
    app.add_middleware(_McpMountGuard)
    return app

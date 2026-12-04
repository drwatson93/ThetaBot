"""REST bot API. Bearer header only. MCP (PR 5) calls the same service functions.

Viewer Basic on a mutation is still 403. A valid bot key is never 403. A missing
or bad bearer is 401. ``BOT_API_KEYS`` unset rejects every call.
"""
from __future__ import annotations

import inspect
from typing import TYPE_CHECKING

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasicCredentials

from ..services.bot_auth import (
    BotActor, authenticate_bearer, parse_bearer_header, safe_request_id,
)
from ..services.bot_config import (
    BotConflict, BotError, add_tickers, get_criteria, list_audit, list_rules,
    list_watchlist, remove_tickers, update_criteria, update_rule,
)
from ..services.bot_scan import (
    BotFailure, BotNotFound, BotRateLimited, get_health, get_hit, get_scan_status,
    list_hits, pause_scanner, resume_scanner, run_scan, test_webhook,
)
from .auth import VIEWER, _basic, identify_role

if TYPE_CHECKING:
    from .app import WebDeps


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Unauthorized",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _viewer_forbidden() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="view-only login cannot change state",
    )


def require_bot(
    credentials: HTTPBasicCredentials | None = Depends(_basic),
    authorization: str | None = Header(default=None),
    x_request_id: str | None = Header(default=None),
) -> BotActor:
    """Bearer secret, else 403 for a viewer mutation attempt, else 401.

    Query-string tokens are not consulted. A valid key is not a viewer.
    """
    token = parse_bearer_header(authorization)
    key_id = authenticate_bearer(token)
    if key_id is not None and token is not None:
        return BotActor(key_id=key_id, request_id=safe_request_id(x_request_id, token))
    if identify_role(credentials) == VIEWER:
        raise _viewer_forbidden()
    raise _unauthorized()


def _http_error(exc: Exception):
    if isinstance(exc, BotRateLimited):
        return JSONResponse(
            {"ok": False, "error": str(exc)},
            status_code=429,
            headers={"Retry-After": str(exc.retry_after)},
        )
    if isinstance(exc, BotNotFound):
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    if isinstance(exc, BotConflict):
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    if isinstance(exc, BotFailure):
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    if isinstance(exc, BotError):
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return None


def _run(fn):
    try:
        return fn()
    except Exception as exc:
        response = _http_error(exc)
        if response is not None:
            return response
        raise


async def _call(fn):
    try:
        result = fn()
        if inspect.isawaitable(result):
            return await result
        return result
    except Exception as exc:
        response = _http_error(exc)
        if response is not None:
            return response
        raise


def make_bot_router(deps: "WebDeps") -> APIRouter:
    router = APIRouter(prefix="/api/bot")

    @router.get("/watchlist")
    async def get_watchlist(_actor: BotActor = Depends(require_bot)) -> dict:
        return list_watchlist(deps.settings)

    @router.post("/add_tickers")
    async def post_add_tickers(
        body: dict | None = Body(default=None),
        actor: BotActor = Depends(require_bot),
    ):
        return _run(lambda: add_tickers(deps.settings, body, actor, deps.audit))

    @router.post("/remove_tickers")
    async def post_remove_tickers(
        body: dict | None = Body(default=None),
        actor: BotActor = Depends(require_bot),
    ):
        return _run(lambda: remove_tickers(deps.settings, body, actor, deps.audit))

    @router.get("/criteria")
    async def get_criteria_route(
        scope: str = Query(default="both"),
        _actor: BotActor = Depends(require_bot),
    ):
        return _run(lambda: get_criteria(deps.settings, scope))

    @router.post("/criteria")
    async def post_criteria(
        body: dict | None = Body(default=None),
        actor: BotActor = Depends(require_bot),
    ):
        return _run(lambda: update_criteria(deps.settings, body, actor, deps.audit))

    @router.get("/rules")
    async def get_rules(_actor: BotActor = Depends(require_bot)) -> dict:
        return list_rules(deps.settings)

    @router.post("/rules")
    async def post_rule(
        body: dict | None = Body(default=None),
        actor: BotActor = Depends(require_bot),
    ):
        return _run(lambda: update_rule(deps.settings, body, actor, deps.audit))

    @router.get("/audit")
    async def get_audit(_actor: BotActor = Depends(require_bot)) -> dict:
        return list_audit(deps.audit)

    @router.post("/pause_scanner")
    async def post_pause_scanner(
        body: dict | None = Body(default=None),
        actor: BotActor = Depends(require_bot),
    ):
        return _run(lambda: pause_scanner(deps, body, actor))

    @router.post("/resume_scanner")
    async def post_resume_scanner(
        body: dict | None = Body(default=None),
        actor: BotActor = Depends(require_bot),
    ):
        return _run(lambda: resume_scanner(deps, body, actor))

    @router.post("/run_scan")
    async def post_run_scan(
        body: dict | None = Body(default=None),
        actor: BotActor = Depends(require_bot),
    ):
        return await _call(lambda: run_scan(deps, body, actor))

    @router.get("/scan_status")
    async def get_scan_status_route(_actor: BotActor = Depends(require_bot)):
        return _run(lambda: get_scan_status(deps))

    @router.get("/hits")
    async def get_hits(
        status_filter: str | None = Query(default=None, alias="status"),
        limit: int = Query(default=50),
        _actor: BotActor = Depends(require_bot),
    ):
        return _run(lambda: list_hits(deps, status=status_filter, limit=limit))

    @router.get("/hits/{alert_id}")
    async def get_hit_route(
        alert_id: str,
        _actor: BotActor = Depends(require_bot),
    ):
        return _run(lambda: get_hit(deps, alert_id))

    @router.post("/test_webhook")
    async def post_test_webhook(_actor: BotActor = Depends(require_bot)):
        return await _call(lambda: test_webhook(deps))

    @router.get("/health")
    async def get_health_route(_actor: BotActor = Depends(require_bot)):
        return _run(lambda: get_health(deps))

    return router

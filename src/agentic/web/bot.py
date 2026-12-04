"""REST bot config API. Bearer header only. MCP (PR 5) calls the same service functions.

Viewer Basic on a mutation is still 403. A valid bot key is never 403. A missing
or bad bearer is 401. ``BOT_API_KEYS`` unset rejects every call.
"""
from __future__ import annotations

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


def _run(fn):
    try:
        return fn()
    except BotConflict as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except BotError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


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

    return router

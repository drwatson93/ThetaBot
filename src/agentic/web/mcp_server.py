"""Streamable HTTP MCP server for the bot catalog.

This is not the Robinhood client in ``brokers/robinhood_mcp.py``. Nothing here
forwards a tool name, argument, or call to that client. Each tool calls the same
in-process service function as ``/api/bot``.

Auth is the ``BOT_API_KEYS`` bearer on ``Authorization``. ``CONTROL_TOKEN`` is not
accepted. A query-string token is ignored. Tool errors use the same messages as
REST, with the HTTP status as ``code`` and ``retry_after`` when the scan gap says
429. ``/health`` stays a separate unauthenticated route.
"""
from __future__ import annotations

import contextvars
import inspect
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import Receive, Scope, Send

from ..services.bot_auth import BotActor, mcp_actor
from ..services.bot_config import (
    BotConflict, BotError, add_tickers, get_criteria, list_audit, list_rules,
    list_watchlist, remove_tickers, update_criteria, update_rule,
)
from ..services.bot_scan import (
    BotFailure, BotNotFound, BotRateLimited, _public, _redact_text, _webhook_secrets,
    get_health, get_hit, get_scan_status, list_hits, pause_scanner, resume_scanner,
    run_scan, test_webhook,
)

log = logging.getLogger("agentic.mcp")

_ALERTS = "ThetaBot only alerts and cannot trade."
INSTRUCTIONS = (
    "ThetaBot only alerts and cannot trade. "
    "Tools read and edit the watchlist, criteria, and exit rules, pause or resume "
    "a pause a bot key made, run one scan, and read alert hits. "
    "An owner or safety pause cannot be resumed here. "
    "This server does not place, cancel, or exercise orders, and it does not forward "
    "tool calls to the broker."
)
_BANNED_KEYS = frozenset({"account_number", "account", "balance", "balances"})


def _schema(properties: dict[str, Any] | None = None, required: tuple[str, ...] = ()) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
        "additionalProperties": True,
    }
    if required:
        body["required"] = list(required)
    return body


@dataclass(frozen=True)
class BotMcpTool:
    name: str
    description: str
    input_schema: dict[str, Any]


def _described(name: str, summary: str, schema: dict[str, Any]) -> BotMcpTool:
    text = summary.rstrip()
    if not text.endswith(_ALERTS):
        text = f"{text} {_ALERTS}"
    return BotMcpTool(name, text, schema)


BOT_MCP_TOOLS: tuple[BotMcpTool, ...] = (
    _described(
        "list_watchlist",
        "List watchlist tickers and per-ticker overrides.",
        _schema(),
    ),
    _described(
        "add_tickers",
        "Add tickers to the watchlist. Only add names the owner is willing to hold; a short put can be assigned.",
        _schema(
            {
                "tickers": {"type": "array", "items": {"type": "string"}},
                "per_ticker": {"type": "object"},
            },
            ("tickers",),
        ),
    ),
    _described(
        "remove_tickers",
        "Remove tickers from the watchlist and their per-ticker overrides.",
        _schema({"tickers": {"type": "array", "items": {"type": "string"}}}, ("tickers",)),
    ),
    _described(
        "get_criteria",
        "Read scan criteria, sizing, macro flags, and the trading start. scope is csp, cc, or both.",
        _schema({"scope": {"type": "string", "enum": ["csp", "cc", "both"]}}),
    ),
    _described(
        "update_criteria",
        "Change scan criteria, sizing, or macro flags inside the allowed bounds.",
        _schema({
            "criteria": {"type": "object"},
            "cc_criteria": {"type": "object"},
            "sizing": {"type": "object"},
            "earnings_gate": {"type": "boolean"},
            "scan_interval_seconds": {"type": "integer"},
            "enabled": {"type": "boolean"},
            "macro": {"type": "object"},
            "risk": {"type": "object"},
            "trading_start": {"type": "string"},
        }),
    ),
    _described(
        "list_rules",
        "List exit rules and the rules signature needed to update one.",
        _schema(),
    ),
    _described(
        "update_rule",
        "Enable or retune one exit rule. Send the rules_base signature from list_rules.",
        _schema(
            {
                "name": {"type": "string"},
                "enabled": {"type": "boolean"},
                "params": {"type": "object"},
                "rules_base": {"type": "string"},
            },
            ("name", "rules_base"),
        ),
    ),
    _described(
        "list_audit",
        "List recent config, pause, and scan-request audit rows. Rows store the key id, never the secret.",
        _schema(),
    ),
    _described(
        "pause_scanner",
        "Pause new alert webhooks. A pause this bot did not make is left in place.",
        _schema({"reason": {"type": "string"}}),
    ),
    _described(
        "resume_scanner",
        "Resume a pause a bot key made. An owner or safety pause is refused.",
        _schema({"reason": {"type": "string"}}),
    ),
    _described(
        "run_scan",
        "Run one read-only scan. One scan at a time, and not again for 300 seconds. "
        "force still only reads. Webhooks stay held while paused.",
        _schema({"force": {"type": "boolean"}}),
    ),
    _described(
        "get_scan_status",
        "Read whether the scanner is enabled, paused, and when it last ran.",
        _schema(),
    ),
    _described(
        "list_hits",
        "List alert hits. status is new, taken, stale, or expired.",
        _schema({"status": {"type": "string"}, "limit": {"type": "integer"}}),
    ),
    _described(
        "get_hit",
        "Read one alert hit by id.",
        _schema({"alert_id": {"type": "string"}}, ("alert_id",)),
    ),
    _described(
        "test_webhook",
        "Send one test webhook. The response does not include the URL or header value.",
        _schema(),
    ),
    _described(
        "get_health",
        "Read the same health body as the public health check, including the order lock. "
        "Calling this tool still requires a bot key.",
        _schema(),
    ),
)
BOT_MCP_TOOL_NAMES: tuple[str, ...] = tuple(tool.name for tool in BOT_MCP_TOOLS)


def mcp_error_body(exc: Exception) -> dict[str, Any] | None:
    """REST status and message for a service error, or None when it is unexpected.

    401 is the HTTP bearer gate, not a service exception. A missing in-process
    actor still uses code 401 with the same ``Unauthorized`` detail.
    """
    if isinstance(exc, BotRateLimited):
        return {
            "ok": False,
            "error": str(exc),
            "code": 429,
            "retry_after": exc.retry_after,
        }
    if isinstance(exc, BotNotFound):
        return {"ok": False, "error": str(exc), "code": 404}
    if isinstance(exc, BotConflict):
        return {"ok": False, "error": str(exc), "code": 409}
    if isinstance(exc, BotFailure):
        return {"ok": False, "error": str(exc), "code": 500}
    if isinstance(exc, BotError):
        return {"ok": False, "error": str(exc), "code": 400}
    return None


def _account_number(deps: Any) -> str | None:
    robinhood = getattr(getattr(deps, "settings", None), "robinhood", None)
    raw = getattr(robinhood, "account_number", None)
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _drop_banned(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            str(key): _drop_banned(value)
            for key, value in obj.items()
            if str(key).casefold() not in _BANNED_KEYS
        }
    if isinstance(obj, list):
        return [_drop_banned(value) for value in obj]
    return obj


def _redact_obj(obj: Any, secrets: list[str]) -> Any:
    if isinstance(obj, str):
        return _redact_text(obj, secrets)
    if isinstance(obj, dict):
        return {key: _redact_obj(value, secrets) for key, value in obj.items()}
    if isinstance(obj, list):
        return [_redact_obj(value, secrets) for value in obj]
    return obj


def shape_mcp_payload(deps: Any, obj: Any) -> Any:
    """Same public shape as the REST bot API, plus no balance keys.

    Webhook URL, header value, bot secret, and account number text are redacted.
    """
    shaped = _drop_banned(_public(obj))
    secrets = list(_webhook_secrets())
    account = _account_number(deps)
    if account:
        secrets.append(account)
    secrets = sorted({secret for secret in secrets if secret}, key=len, reverse=True)
    return _redact_obj(shaped, secrets)


def _json_object(deps: Any, payload: Any) -> dict[str, Any]:
    shaped = shape_mcp_payload(deps, payload)
    ready = json.loads(json.dumps(shaped))
    if not isinstance(ready, dict):
        raise TypeError("mcp result was not an object")
    return ready


def _tool_result(deps: Any, payload: Any, *, error: bool) -> types.CallToolResult:
    body = _json_object(deps, payload)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(body))],
        structuredContent=body,
        isError=error,
    )


def _safe_result(deps: Any, payload: Any, *, error: bool = True) -> types.CallToolResult:
    """A tool result. A shaping failure stays a generic error and is not returned."""
    try:
        return _tool_result(deps, payload, error=error)
    except Exception as exc:  # noqa: BLE001 — the client must not see the raw failure
        log.warning("mcp result could not be shaped (%s)", type(exc).__name__)
        body = {"ok": False, "error": "request failed", "code": 500}
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(body))],
            structuredContent=body,
            isError=True,
        )


def _arguments(raw: dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise BotError("Request body must be an object.")
    return raw


def _scope(args: dict[str, Any]) -> str:
    scope = args.get("scope", "both")
    return "both" if scope is None else scope


def _alert_id(args: dict[str, Any]) -> str:
    alert_id = args.get("alert_id")
    if not isinstance(alert_id, str) or not alert_id.strip():
        raise BotError("alert_id is required.")
    return alert_id


def _list_watchlist(deps: Any, _args: dict[str, Any], _actor: BotActor) -> dict[str, Any]:
    return list_watchlist(deps.settings)


def _add_tickers(deps: Any, args: dict[str, Any], actor: BotActor) -> dict[str, Any]:
    return add_tickers(deps.settings, args, actor, deps.audit)


def _remove_tickers(deps: Any, args: dict[str, Any], actor: BotActor) -> dict[str, Any]:
    return remove_tickers(deps.settings, args, actor, deps.audit)


def _get_criteria(deps: Any, args: dict[str, Any], _actor: BotActor) -> dict[str, Any]:
    return get_criteria(deps.settings, _scope(args))


def _update_criteria(deps: Any, args: dict[str, Any], actor: BotActor) -> dict[str, Any]:
    return update_criteria(deps.settings, args, actor, deps.audit)


def _list_rules(deps: Any, _args: dict[str, Any], _actor: BotActor) -> dict[str, Any]:
    return list_rules(deps.settings)


def _update_rule(deps: Any, args: dict[str, Any], actor: BotActor) -> dict[str, Any]:
    return update_rule(deps.settings, args, actor, deps.audit)


def _list_audit(deps: Any, _args: dict[str, Any], _actor: BotActor) -> dict[str, Any]:
    return list_audit(deps.audit)


def _pause_scanner(deps: Any, args: dict[str, Any], actor: BotActor) -> dict[str, Any]:
    return pause_scanner(deps, args, actor)


def _resume_scanner(deps: Any, args: dict[str, Any], actor: BotActor) -> dict[str, Any]:
    return resume_scanner(deps, args, actor)


async def _run_scan(deps: Any, args: dict[str, Any], actor: BotActor) -> dict[str, Any]:
    return await run_scan(deps, args, actor)


def _get_scan_status(deps: Any, _args: dict[str, Any], _actor: BotActor) -> dict[str, Any]:
    return get_scan_status(deps)


def _list_hits(deps: Any, args: dict[str, Any], _actor: BotActor) -> dict[str, Any]:
    status = args["status"] if "status" in args else None
    limit = args["limit"] if "limit" in args else 50
    return list_hits(deps, status=status, limit=limit)


def _get_hit(deps: Any, args: dict[str, Any], _actor: BotActor) -> dict[str, Any]:
    return get_hit(deps, _alert_id(args))


async def _test_webhook(deps: Any, _args: dict[str, Any], _actor: BotActor) -> dict[str, Any]:
    return await test_webhook(deps)


def _get_health(deps: Any, _args: dict[str, Any], _actor: BotActor) -> dict[str, Any]:
    return get_health(deps)


_HANDLERS = {
    "list_watchlist": _list_watchlist,
    "add_tickers": _add_tickers,
    "remove_tickers": _remove_tickers,
    "get_criteria": _get_criteria,
    "update_criteria": _update_criteria,
    "list_rules": _list_rules,
    "update_rule": _update_rule,
    "list_audit": _list_audit,
    "pause_scanner": _pause_scanner,
    "resume_scanner": _resume_scanner,
    "run_scan": _run_scan,
    "get_scan_status": _get_scan_status,
    "list_hits": _list_hits,
    "get_hit": _get_hit,
    "test_webhook": _test_webhook,
    "get_health": _get_health,
}
assert tuple(_HANDLERS) == BOT_MCP_TOOL_NAMES


async def _invoke(deps: Any, name: str, args: dict[str, Any], actor: BotActor) -> Any:
    handler = _HANDLERS.get(name)
    if handler is None:
        raise BotNotFound("Unknown tool")
    result = handler(deps, args, actor)
    if inspect.isawaitable(result):
        return await result
    return result


def _header(scope: Scope, name: str) -> str | None:
    target = name.lower().encode("latin-1")
    for key, value in scope.get("headers") or []:
        if key.lower() == target:
            text = value.decode("latin-1").strip()
            return text or None
    return None


def _current_actor(server: Server) -> BotActor | None:
    try:
        request = server.request_context.request
    except LookupError:
        return None
    if request is None:
        return None
    state = request.scope.get("state")
    if state is None:
        return None
    try:
        actor = state["bot_actor"]
    except (KeyError, TypeError):
        return None
    return actor if isinstance(actor, BotActor) else None


# Defaults cover local dev, Starlette's testserver host, the in-process test client
# (Host: test), and Render's public host. ``*.onrender.com`` is a suffix. mcp 1.28.1
# itself only matches an exact host or a ``host:*`` port pattern, so a suffix hit is
# added as that request's concrete header before the transport check.
_DEFAULT_MCP_HOSTS = (
    "localhost",
    "localhost:*",
    "127.0.0.1",
    "127.0.0.1:*",
    "[::1]",
    "[::1]:*",
    "test",
    "testserver",
    "*.onrender.com",
)
_DEFAULT_MCP_ORIGINS = (
    "http://localhost",
    "http://localhost:*",
    "https://localhost",
    "https://localhost:*",
    "http://127.0.0.1",
    "http://127.0.0.1:*",
    "https://127.0.0.1",
    "https://127.0.0.1:*",
    "http://[::1]",
    "http://[::1]:*",
    "https://[::1]",
    "https://[::1]:*",
    "http://test",
    "http://testserver",
    "https://*.onrender.com",
)


def _csv_setting(name: str, default: tuple[str, ...]) -> list[str]:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return list(default)
    return [part.strip() for part in raw.split(",") if part.strip()]


# A DNS label is [a-z0-9-], not empty, and not leading or trailing hyphen.
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SUFFIX_FORBIDDEN = frozenset("@?#/*")

# The library matches Host and Origin by exact string. A suffix hit is admitted
# for this request only, via a context var the allow-list consults. The shared
# lists are never appended to.
_ADMITTED_HOST: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_admitted_host", default=None,
)
_ADMITTED_ORIGIN: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_admitted_origin", default=None,
)


class _AdmitList(list[str]):
    """Base allow-list plus the one host or origin admitted on this request."""

    def __init__(self, base: list[str], admitted: contextvars.ContextVar[str | None]) -> None:
        super().__init__(base)
        self._admitted = admitted

    def __contains__(self, item: object) -> bool:
        if super().__contains__(item):
            return True
        current = self._admitted.get()
        return current is not None and item == current


def _dns_hostname(host: str) -> bool:
    if not host or len(host) > 253 or host.startswith(".") or host.endswith("."):
        return False
    labels = host.split(".")
    return all(
        bool(_DNS_LABEL.fullmatch(label)) and len(label) <= 63 for label in labels
    )


def _split_host_port(value: str) -> tuple[str, str | None] | None:
    """``name`` or ``name:port``. More than one colon is not a DNS host."""
    if value.count(":") > 1:
        return None
    if ":" not in value:
        return value, None
    host, port = value.split(":", 1)
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        return None
    return host, port


def _suffix_match(value: str, pattern: str) -> bool:
    """``*.example.com`` matches ``a.example.com``, not the apex or a lookalike.

    The host must be DNS labels (``[a-z0-9-]``, optional ``:port``). ``@``,
    ``?``, ``#``, ``/``, ``*``, and whitespace never match.
    """
    if not pattern.startswith("*."):
        return False
    if any(ch.isspace() for ch in value) or any(ch in _SUFFIX_FORBIDDEN for ch in value):
        return False
    parsed = _split_host_port(value.lower())
    if parsed is None:
        return False
    host, _port = parsed
    if not _dns_hostname(host):
        return False
    suffix = pattern[2:].lower()
    if not _dns_hostname(suffix):
        return False
    host_labels = host.split(".")
    suffix_labels = suffix.split(".")
    if len(host_labels) <= len(suffix_labels):
        return False
    return host_labels[-len(suffix_labels):] == suffix_labels


def _pattern_match(value: str, pattern: str) -> bool:
    if any(ch.isspace() for ch in value) or any(ch.isspace() for ch in pattern):
        return False
    got = value.lower()
    wanted = pattern.lower()
    if not got or not wanted:
        return False
    if "://" in wanted and "*." in wanted:
        scheme, _, rest = wanted.partition("://")
        if not got.startswith(scheme + "://"):
            return False
        return _suffix_match(got[len(scheme) + 3 :], rest)
    if wanted.startswith("*."):
        return _suffix_match(got, wanted)
    if wanted.endswith(":*"):
        return got.startswith(wanted[:-2] + ":")
    return got == wanted


def _admitted_concrete(header: str | None, allowed: list[str]) -> str | None:
    """The header to admit for this request, or None when it is not a pattern hit.

    Exact entries are already on the list. Membership uses ``list.__contains__``
    so a previous request's context var cannot count as shared state.
    """
    if not header or list.__contains__(allowed, header):
        return None
    if any(_pattern_match(header, pattern) for pattern in allowed):
        return header
    return None


def mcp_security_settings() -> TransportSecuritySettings:
    """DNS-rebinding settings. Env replaces the defaults when the variable is set.

    ``MCP_ALLOWED_HOSTS`` and ``MCP_ALLOWED_ORIGINS`` are comma-separated. An empty
    or unset value keeps the defaults (localhost, testserver, ``*.onrender.com``).
    Suffix matches are admitted per request and are not stored on these lists.
    """
    settings = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_csv_setting("MCP_ALLOWED_HOSTS", _DEFAULT_MCP_HOSTS),
        allowed_origins=_csv_setting("MCP_ALLOWED_ORIGINS", _DEFAULT_MCP_ORIGINS),
    )
    settings.allowed_hosts = _AdmitList(list(settings.allowed_hosts), _ADMITTED_HOST)
    settings.allowed_origins = _AdmitList(list(settings.allowed_origins), _ADMITTED_ORIGIN)
    return settings


def admit_transport_headers(scope: Scope, settings: TransportSecuritySettings) -> None:
    """Let a suffix-pattern host or origin through the library's exact-match check.

    The concrete header is stored on a context var for this request. The shared
    allow-lists are not modified.
    """
    host = _header(scope, "host")
    origin = _header(scope, "origin")
    if not settings.enable_dns_rebinding_protection:
        _ADMITTED_HOST.set(None)
        _ADMITTED_ORIGIN.set(None)
        return
    _ADMITTED_HOST.set(_admitted_concrete(host, settings.allowed_hosts))
    _ADMITTED_ORIGIN.set(_admitted_concrete(origin, settings.allowed_origins))


async def bearer_unauthorized(send: Send) -> None:
    body = b'{"detail":"Unauthorized"}'
    await send({
        "type": "http.response.start",
        "status": 401,
        "headers": [
            (b"content-type", b"application/json"),
            (b"www-authenticate", b"Bearer"),
            (b"content-length", str(len(body)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": body})


class _McpEndpoint:
    """Bearer gate in front of the streamable HTTP session manager."""

    def __init__(
        self,
        manager: StreamableHTTPSessionManager,
        security: TransportSecuritySettings,
    ) -> None:
        self.manager = manager
        self.security = security

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        # Query-string tokens are not read. CONTROL_TOKEN is not a bot key here.
        actor = mcp_actor(_header(scope, "authorization"), _header(scope, "x-request-id"))
        if actor is None:
            await bearer_unauthorized(send)
            return
        admit_transport_headers(scope, self.security)
        state = scope.get("state")
        if state is None:
            state = {}
            scope["state"] = state
        state["bot_actor"] = actor
        await self.manager.handle_request(scope, receive, send)


def build_mcp(deps: Any) -> tuple[_McpEndpoint, StreamableHTTPSessionManager]:
    """Build the in-process server and the session manager the app lifespan starts."""
    server: Server = Server("ThetaBot", version="0.1.0", instructions=INSTRUCTIONS)

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=tool.name,
                description=tool.description,
                inputSchema=tool.input_schema,
            )
            for tool in BOT_MCP_TOOLS
        ]

    @server.call_tool(validate_input=False)
    async def _dispatch(name: str, arguments: dict[str, Any] | None) -> types.CallToolResult:
        actor = _current_actor(server)
        if actor is None:
            return _safe_result(deps, {"ok": False, "error": "Unauthorized", "code": 401})
        try:
            data = await _invoke(deps, name, _arguments(arguments), actor)
        except Exception as exc:
            body = mcp_error_body(exc)
            if body is None:
                log.warning("mcp tool failed (%s)", type(exc).__name__)
                body = {"ok": False, "error": "request failed", "code": 500}
            return _safe_result(deps, body)
        return _safe_result(deps, data, error=False)

    security = mcp_security_settings()
    manager = StreamableHTTPSessionManager(
        app=server,
        json_response=True,
        stateless=True,
        security_settings=security,
    )
    return _McpEndpoint(manager, security), manager

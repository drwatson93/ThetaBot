"""The application tree has no order-placing surface.

Walks ``src/`` only. Comments are not scanned, and session-clock names such as
``is_order_window`` are not write tools. The denylist may appear in this file.
"""
from __future__ import annotations

import ast
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from agentic.brokers.robinhood_mcp import (
    READ_ONLY_MCP_TOOLS,
    RobinhoodMCPBroker,
    RobinhoodWriteBlocked,
    assert_mcp_tool_allowed,
)
from agentic.config import Settings

_SRC = Path(__file__).resolve().parents[1] / "src"

# Function and attribute names. Prefixes keep ``is_order_window`` out.
_NAME_PREFIXES = ("place_", "cancel_", "review_", "submit_", "replace_")

# Exact string literals. Order-history tools left the adapter with the order reads.
_DENIED_LITERALS = frozenset({
    "place_option_order",
    "place_equity_order",
    "place_crypto_order",
    "cancel_option_order",
    "cancel_equity_order",
    "cancel_crypto_order",
    "review_option_order",
    "review_equity_order",
    "preview_crypto_order",
    "exercise_option",
    "cancel_option_exercise",
    "get_option_orders",
    "get_equity_orders",
    "get_crypto_orders",
})

_EXACT_READS = frozenset({
    "get_accounts",
    "get_earnings_results",
    "get_equity_fundamentals",
    "get_equity_historicals",
    "get_equity_positions",
    "get_equity_quotes",
    "get_financials",
    "get_index_quotes",
    "get_indexes",
    "get_option_chains",
    "get_option_instruments",
    "get_option_positions",
    "get_option_quotes",
    "get_portfolio",
})

# capabilities() stays: /control/broker-status still reads the order flags.
_PUBLIC_METHODS = frozenset({
    "connect",
    "capabilities",
    "get_open_positions",
    "get_equity_positions",
    "get_buying_power",
    "get_account_value",
    "list_accounts",
    "get_index_quote",
})

_ABSENT = (
    "submit_open_order",
    "submit_close_order",
    "submit_equity_order",
    "cancel_order",
    "review_open_order",
    "place_option_order",
)


def _forbidden_name(name: str) -> bool:
    if name == "exercise_option":
        return True
    return name.startswith(_NAME_PREFIXES)


def _broker() -> RobinhoodMCPBroker:
    return RobinhoodMCPBroker(account_number="00000000", settings=Settings())


def test_src_has_no_order_surface():
    offenders: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(_SRC.parents[0])
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if _forbidden_name(node.name):
                    offenders.append(f"{rel}:{node.lineno} function {node.name}")
            elif isinstance(node, ast.Attribute) and _forbidden_name(node.attr):
                offenders.append(f"{rel}:{node.lineno} attribute {node.attr}")
            elif isinstance(node, ast.Constant) and node.value in _DENIED_LITERALS:
                offenders.append(f"{rel}:{node.lineno} literal {node.value}")
    assert offenders == []


def test_read_allowlist_is_exact_and_has_no_off_switch():
    assert READ_ONLY_MCP_TOOLS == _EXACT_READS
    assert READ_ONLY_MCP_TOOLS.isdisjoint(_DENIED_LITERALS)
    tree = ast.parse(
        (_SRC / "agentic" / "brokers" / "robinhood_mcp.py").read_text(encoding="utf-8")
    )
    methods = [
        item
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "RobinhoodMCPBroker"
        for item in node.body
        if isinstance(item, ast.AsyncFunctionDef) and item.name == "_read"
    ]
    assert len(methods) == 1
    names = [node.id for node in ast.walk(methods[0]) if isinstance(node, ast.Name)]
    assert "ORDERS_HARD_DISABLED" not in names
    assert "assert_mcp_tool_allowed" in names
    assert "READ_ONLY_MCP_TOOLS" in names


def test_adapter_public_methods_are_the_read_list():
    broker = _broker()
    names = dir(broker)
    for name in _ABSENT:
        assert name not in names
    public = {
        name for name in names
        if not name.startswith("_") and callable(getattr(broker, name))
    }
    assert public == _PUBLIC_METHODS


def test_capabilities_ignore_order_tools():
    broker = _broker()
    broker._connected = True
    broker._account_number = "00000000"
    broker._tools = [
        "place_option_order",
        "get_option_orders",
        "get_option_positions",
        "get_accounts",
    ]
    broker._roles = RobinhoodMCPBroker._resolve_roles(broker._tools)
    caps = broker.capabilities()
    assert caps.supports_options_orders is False
    assert caps.supports_equity_orders is False
    assert broker._roles == {"list_positions": "get_option_positions"}
    for name in ("place_option_order", "get_option_orders", "get_equity_orders", "get_crypto_orders"):
        with pytest.raises(RobinhoodWriteBlocked):
            assert_mcp_tool_allowed(name)


@pytest.mark.asyncio
async def test_read_refuses_place_before_a_session(monkeypatch):
    opened = {"n": 0}

    @asynccontextmanager
    async def forbidden():
        opened["n"] += 1
        raise AssertionError("session opened")
        yield  # pragma: no cover

    broker = _broker()
    monkeypatch.setattr(broker, "_session", forbidden)
    with pytest.raises(RobinhoodWriteBlocked):
        await broker._read("place_option_order", {})
    with pytest.raises(RobinhoodWriteBlocked):
        await broker._read("get_option_orders", {})
    assert opened["n"] == 0

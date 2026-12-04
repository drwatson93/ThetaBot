"""The application tree has no order-placing surface.

Walks ``src/`` only. Comments are not scanned. Session-clock names such as
``is_order_window`` and the phrase ``order window`` are not write tools.
``preview_weekly`` is the weekly-report route, not an order preview.
The denylist may appear in this file. Fixture snippets are scanned as strings,
never written into ``src/``.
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

# Leading underscores are stripped before this check, so ``_submit_open_order``
# is the same shape as ``submit_open_order``. ``is_order_window`` does not match.
_WRITE_PREFIXES = (
    "place_",
    "cancel_",
    "replace_",
    "review_",
    "preview_",
    "submit_",
    "exercise_",
)

# Not an order tool. The route is POST /control/preview-weekly.
_ALLOWED_NAMES = frozenset({"preview_weekly"})

# A ``__getattr__`` / ``__getattribute__`` on a broker can hand back callables for
# any write name without defining those names on the class.
_HOOKS = frozenset({"__getattr__", "__getattribute__"})

# Order-history tools are not writes, and the prefix list does not cover them.
# They still must not come back as literals.
_HISTORY_LITERALS = frozenset({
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


def _stem(name: str) -> str:
    return name.lstrip("_")


def _is_write_identifier(name: str) -> bool:
    stem = _stem(name.strip())
    if not stem or stem in _ALLOWED_NAMES:
        return False
    return stem.startswith(_WRITE_PREFIXES)


def _literal_text(value: object) -> str | None:
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return None
    if isinstance(value, str):
        return value.strip()
    return None


def _is_forbidden_literal(value: object) -> bool:
    text = _literal_text(value)
    if text is None:
        return False
    if text in _HISTORY_LITERALS or _stem(text) in _HISTORY_LITERALS:
        return True
    # The session clock talks about an "order window". That phrase is not a tool.
    if "order window" in text and not _is_write_identifier(text):
        return False
    return _is_write_identifier(text)


def _is_broker_path(filename: str) -> bool:
    parts = Path(filename).parts
    try:
        index = parts.index("brokers")
    except ValueError:
        return False
    return index > 0 and parts[index - 1] == "agentic"


def _watch_class(class_name: str, brokers_file: bool) -> bool:
    if brokers_file:
        return True
    return "Broker" in class_name or "Adapter" in class_name


def _assigned_hooks(stmt: ast.AST) -> list[tuple[str, int]]:
    targets: list[ast.AST] = []
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name in _HOOKS:
        return [(stmt.name, stmt.lineno)]
    if isinstance(stmt, ast.Assign):
        targets = list(stmt.targets)
    elif isinstance(stmt, ast.AnnAssign):
        targets = [stmt.target]
    found: list[tuple[str, int]] = []
    for target in targets:
        if isinstance(target, ast.Name) and target.id in _HOOKS:
            found.append((target.id, stmt.lineno))
    return found


def _offenders_in_tree(tree: ast.AST, rel: str) -> list[str]:
    offenders: list[str] = []
    brokers_file = _is_broker_path(rel)
    if brokers_file:
        for stmt in tree.body:
            for hook, lineno in _assigned_hooks(stmt):
                offenders.append(f"{rel}:{lineno} hook module.{hook}")
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or not _watch_class(node.name, brokers_file):
            continue
        for stmt in node.body:
            for hook, lineno in _assigned_hooks(stmt):
                offenders.append(f"{rel}:{lineno} hook {node.name}.{hook}")
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _is_write_identifier(node.name):
                offenders.append(f"{rel}:{node.lineno} function {node.name}")
        elif isinstance(node, ast.Attribute) and _is_write_identifier(node.attr):
            offenders.append(f"{rel}:{node.lineno} attribute {node.attr}")
        elif isinstance(node, ast.Name) and _is_write_identifier(node.id):
            offenders.append(f"{rel}:{node.lineno} name {node.id}")
        elif isinstance(node, ast.arg) and _is_write_identifier(node.arg):
            offenders.append(f"{rel}:{node.lineno} argument {node.arg}")
        elif isinstance(node, ast.keyword) and node.arg and _is_write_identifier(node.arg):
            offenders.append(f"{rel}:{node.lineno} keyword {node.arg}")
        elif isinstance(node, ast.alias):
            for alias in (node.name, node.asname):
                if alias and _is_write_identifier(alias):
                    offenders.append(f"{rel}:{node.lineno} alias {alias}")
        elif isinstance(node, ast.Constant) and _is_forbidden_literal(node.value):
            offenders.append(f"{rel}:{node.lineno} literal {node.value!r}")
    return offenders


def _offenders_in_source(source: str, filename: str) -> list[str]:
    tree = ast.parse(source, filename=filename)
    return _offenders_in_tree(tree, filename)


def _broker() -> RobinhoodMCPBroker:
    return RobinhoodMCPBroker(account_number="00000000", settings=Settings())


def test_src_has_no_order_surface():
    offenders: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC.parents[0]).as_posix()
        offenders.extend(_offenders_in_source(path.read_text(encoding="utf-8"), rel))
    assert offenders == []


def test_read_allowlist_is_exact_and_has_no_off_switch():
    assert READ_ONLY_MCP_TOOLS == _EXACT_READS
    assert READ_ONLY_MCP_TOOLS.isdisjoint(_HISTORY_LITERALS)
    assert all(not _is_write_identifier(name) for name in READ_ONLY_MCP_TOOLS)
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
    assert "require_read_only_tool" in names
    guards = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "require_read_only_tool"
    ]
    assert len(guards) == 1
    guard_names = [node.id for node in ast.walk(guards[0]) if isinstance(node, ast.Name)]
    assert "ORDERS_HARD_DISABLED" not in guard_names
    assert "READ_ONLY_MCP_TOOLS" in guard_names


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


def test_broker_getattr_hook_fails_the_guard():
    """A broker ``__getattr__`` can return callables for write names it never defines."""
    source = '''
class RobinhoodMCPBroker:
    def __getattr__(self, name):
        if name.startswith(("submit_", "review_", "place_")) or name == "cancel_order":
            async def _call(*args, **kwargs):
                return None
            return _call
        raise AttributeError(name)

class QuoteAdapter:
    def __getattribute__(self, name):
        return object.__getattribute__(self, name)
'''
    offenders = _offenders_in_source(source, "src/agentic/brokers/added.py")
    assert any("hook RobinhoodMCPBroker.__getattr__" in item for item in offenders)
    assert any("hook QuoteAdapter.__getattribute__" in item for item in offenders)

    outside = _offenders_in_source(
        "class Conn:\n    def __getattr__(self, name):\n        return None\n",
        "src/agentic/store/conn.py",
    )
    assert outside == []


def test_underscore_prefixed_write_names_fail_the_guard():
    source = '''
async def _submit_open_order():
    return None

def _place_and_confirm():
    return None

def __submit_open_order():
    return None
'''
    offenders = _offenders_in_source(source, "src/agentic/services/added.py")
    assert any("function _submit_open_order" in item for item in offenders)
    assert any("function _place_and_confirm" in item for item in offenders)
    assert any("function __submit_open_order" in item for item in offenders)


def test_write_prefixes_on_literals_and_names_fail_the_guard():
    names = (
        "place_advanced_order",
        "cancel_order",
        "replace_option_order",
        "review_advanced_order",
        "preview_crypto_order",
    )
    source = "\n".join(f"{name} = {name!r}" for name in names)
    offenders = _offenders_in_source(source, "src/agentic/services/added.py")
    for name in names:
        assert any(f"name {name}" in item for item in offenders), name
        assert any(f"literal {name!r}" in item for item in offenders), name


def test_session_clock_and_comments_are_not_an_order_surface():
    source = '''
def is_order_window():
    # place_option_order cancel_order review_advanced_order preview_crypto_order
    # replace_option_order submit_open_order exercise_option
    """Does not place_option_order. Outside the order window the scan waits."""
    return "order window"

async def preview_weekly():
    return "outside the order window"
'''
    assert _offenders_in_source(source, "src/agentic/services/market_hours.py") == []

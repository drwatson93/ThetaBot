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
    orders_possible,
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
    """Strip leading underscores only.

    ``_submit_open_order`` and ``__submit_open_order`` both start with ``submit_``
    after the strip. Underscores later in the name stay, so ``is_order_window``
    is not a write tool. Stripping a single leading underscore would leave
    ``__submit_open_order`` starting with ``_`` and the guard would miss it.
    """
    return name.lstrip("_")


def _is_write_identifier(name: str) -> bool:
    stem = _stem(name.strip())
    if not stem or stem in _ALLOWED_NAMES:
        return False
    # A bare prefix such as ``preview_`` is not a tool. The suffix must be non-empty.
    return any(stem.startswith(prefix) and len(stem) > len(prefix) for prefix in _WRITE_PREFIXES)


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


# Robinhood write tools whose names are not write prefixes. ``run_scan`` is also
# the planned bot tool, so an exact-literal ban anywhere in src would block that
# route. These four are refused only as the tool-name argument of an MCP/session
# call (``call_tool``, ``_read``, ``_call_tool``, or the read-only guards).
_RH_CALL_LITERALS = frozenset({
    "add_to_watchlist",
    "create_alert",
    "create_scan",
    "run_scan",
})
_MCP_CALL_ATTRS = frozenset({"call_tool", "_read", "_call_tool"})
_MCP_CALL_NAMES = frozenset({"assert_mcp_tool_allowed", "require_read_only_tool"})


def _control_flow_body(stmt: ast.AST) -> list[ast.AST]:
    """Statements nested under ``if`` / ``try`` / loops, not under a nested function."""
    if isinstance(stmt, ast.If):
        return list(stmt.body) + list(stmt.orelse)
    if isinstance(stmt, ast.Try):
        nested = list(stmt.body) + list(stmt.orelse) + list(stmt.finalbody)
        for handler in stmt.handlers:
            nested.extend(handler.body)
        return nested
    try_star = getattr(ast, "TryStar", None)
    if try_star is not None and isinstance(stmt, try_star):
        nested = list(stmt.body) + list(stmt.orelse) + list(stmt.finalbody)
        for handler in stmt.handlers:
            nested.extend(handler.body)
        return nested
    if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
        return list(stmt.body) + list(stmt.orelse)
    if isinstance(stmt, ast.Match):
        nested: list[ast.AST] = []
        for case in stmt.cases:
            nested.extend(case.body)
        return nested
    return []


def _hooks_in_body(body: list[ast.AST], rel: str, label: str) -> list[str]:
    found: list[str] = []
    for stmt in body:
        for hook, lineno in _assigned_hooks(stmt):
            found.append(f"{rel}:{lineno} hook {label}.{hook}")
        nested = _control_flow_body(stmt)
        if nested:
            found.extend(_hooks_in_body(nested, rel, label))
    return found


def _format_piece(text: str, conversion: int, format_spec: ast.AST | None) -> str | None:
    """Apply an f-string conversion and format spec when both are constant."""
    if conversion == 114:  # !r
        text = repr(text)
    elif conversion == 97:  # !a
        text = ascii(text)
    elif conversion not in (-1, 115):  # none or !s
        return None
    if format_spec is not None:
        spec = _constant_string(format_spec)
        if spec is None:
            return None
        try:
            text = format(text, spec)
        except (TypeError, ValueError):
            return None
    return text


def _constant_string(node: ast.AST | None) -> str | None:
    """Fold a string built only from literals. Names and other calls stay unknown."""
    if node is None:
        return None
    if isinstance(node, ast.Constant):
        return _literal_text(node.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _constant_string(node.left)
        right = _constant_string(node.right)
        if left is None or right is None:
            return None
        return left + right
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        fmt = _constant_string(node.left)
        if fmt is None:
            return None
        if isinstance(node.right, ast.Tuple):
            parts: list[str] = []
            for elt in node.right.elts:
                part = _constant_string(elt)
                if part is None:
                    return None
                parts.append(part)
            try:
                return fmt % tuple(parts)
            except (TypeError, ValueError):
                return None
        arg = _constant_string(node.right)
        if arg is None:
            return None
        try:
            return fmt % arg
        except (TypeError, ValueError):
            return None
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
                continue
            if isinstance(value, ast.FormattedValue):
                part = _constant_string(value.value)
                if part is None:
                    return None
                part = _format_piece(part, value.conversion, value.format_spec)
                if part is None:
                    return None
                parts.append(part)
                continue
            return None
        return "".join(parts)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join":
        sep = _constant_string(node.func.value)
        if sep is None or len(node.args) != 1:
            return None
        seq = node.args[0]
        if not isinstance(seq, (ast.List, ast.Tuple)):
            return None
        bits: list[str] = []
        for elt in seq.elts:
            bit = _constant_string(elt)
            if bit is None:
                return None
            bits.append(bit)
        return sep.join(bits)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
    ):
        fmt = _constant_string(node.func.value)
        if fmt is None:
            return None
        args: list[str] = []
        for arg in node.args:
            part = _constant_string(arg)
            if part is None:
                return None
            args.append(part)
        kwargs: dict[str, str] = {}
        for keyword in node.keywords:
            if keyword.arg is None:
                return None
            part = _constant_string(keyword.value)
            if part is None:
                return None
            kwargs[keyword.arg] = part
        try:
            return fmt.format(*args, **kwargs)
        except (IndexError, KeyError, TypeError, ValueError):
            return None
    return None


def _expr_class_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _record_attr_hook(
    target: ast.AST, lineno: int, rel: str, brokers_file: bool, found: list[str],
) -> None:
    if not isinstance(target, ast.Attribute) or target.attr not in _HOOKS:
        return
    name = _expr_class_name(target.value)
    if name and _watch_class(name, brokers_file):
        found.append(f"{rel}:{lineno} hook {name}.{target.attr}")


def _bases_are_watched(bases: ast.AST | None, brokers_file: bool) -> bool:
    nodes: list[ast.AST] = []
    if isinstance(bases, (ast.Tuple, ast.List)):
        nodes = list(bases.elts)
    elif bases is not None:
        nodes = [bases]
    for elt in nodes:
        name = _expr_class_name(elt)
        if name and _watch_class(name, brokers_file):
            return True
    return False


def _namespace_hooks(namespace: ast.AST) -> list[str]:
    """Hook names in a ``{...}`` display or a ``dict(...)`` call."""
    hooks: list[str] = []
    if isinstance(namespace, ast.Dict):
        for key in namespace.keys:
            hook = _constant_string(key) if key is not None else None
            if hook in _HOOKS:
                hooks.append(hook)
        return hooks
    if (
        isinstance(namespace, ast.Call)
        and isinstance(namespace.func, ast.Name)
        and namespace.func.id == "dict"
    ):
        for keyword in namespace.keywords:
            if keyword.arg in _HOOKS:
                hooks.append(keyword.arg)
    return hooks


def _hook_attach_offenders(node: ast.AST, rel: str, brokers_file: bool) -> list[str]:
    """Hooks attached after the class, including annotations, ``object.__setattr__``, and ``type``."""
    found: list[str] = []
    if isinstance(node, ast.Assign):
        for target in node.targets:
            _record_attr_hook(target, node.lineno, rel, brokers_file, found)
    if isinstance(node, ast.AnnAssign):
        _record_attr_hook(node.target, node.lineno, rel, brokers_file, found)
    if not isinstance(node, ast.Call):
        return found
    func = node.func
    if isinstance(func, ast.Name) and func.id == "setattr" and len(node.args) >= 2:
        name = _expr_class_name(node.args[0])
        hook = _constant_string(node.args[1])
        if name and hook in _HOOKS and _watch_class(name, brokers_file):
            found.append(f"{rel}:{node.lineno} hook {name}.{hook}")
    if isinstance(func, ast.Attribute) and func.attr == "__setattr__" and len(node.args) >= 2:
        name = _expr_class_name(node.args[0])
        hook = _constant_string(node.args[1])
        if name and hook in _HOOKS and _watch_class(name, brokers_file):
            found.append(f"{rel}:{node.lineno} hook {name}.{hook}")
    if isinstance(func, ast.Name) and func.id == "type" and len(node.args) >= 3:
        class_name = _constant_string(node.args[0])
        watched = _bases_are_watched(node.args[1], brokers_file) or (
            bool(class_name) and _watch_class(class_name, brokers_file)
        )
        if watched:
            label = class_name or "type"
            for hook in _namespace_hooks(node.args[2]):
                found.append(f"{rel}:{node.lineno} hook {label}.{hook}")
    return found


def _is_mcp_callee(func: ast.AST) -> bool:
    if isinstance(func, ast.Attribute) and func.attr in _MCP_CALL_ATTRS:
        return True
    if isinstance(func, ast.Name) and func.id in _MCP_CALL_NAMES:
        return True
    if (
        isinstance(func, ast.Call)
        and isinstance(func.func, ast.Name)
        and func.func.id == "getattr"
        and len(func.args) >= 2
    ):
        attr = _constant_string(func.args[1])
        return attr in _MCP_CALL_ATTRS
    return False


def _mcp_tool_arg(node: ast.Call) -> ast.AST | None:
    if not _is_mcp_callee(node.func):
        return None
    for keyword in node.keywords:
        if keyword.arg == "name":
            return keyword.value
    if node.args:
        return node.args[0]
    return None


def _offenders_in_tree(tree: ast.AST, rel: str) -> list[str]:
    offenders: list[str] = []
    brokers_file = _is_broker_path(rel)
    if brokers_file and isinstance(tree, ast.Module):
        offenders.extend(_hooks_in_body(tree.body, rel, "module"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and _watch_class(node.name, brokers_file):
            offenders.extend(_hooks_in_body(node.body, rel, node.name))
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
        elif isinstance(node, (ast.BinOp, ast.JoinedStr, ast.Call)):
            folded = _constant_string(node)
            if folded is not None and _is_forbidden_literal(folded):
                offenders.append(f"{rel}:{node.lineno} literal {folded!r}")
            if isinstance(node, ast.Call):
                arg = _mcp_tool_arg(node)
                tool = _constant_string(arg) if arg is not None else None
                if tool and (tool in _RH_CALL_LITERALS or _is_forbidden_literal(tool)):
                    offenders.append(f"{rel}:{node.lineno} call {tool!r}")
        offenders.extend(_hook_attach_offenders(node, rel, brokers_file))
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
    first_calls = []
    for stmt in methods[0].body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Name)
        ):
            first_calls.append(stmt.value.func.id)
            continue
        break
    assert first_calls[:2] == ["assert_mcp_tool_allowed", "require_read_only_tool"]
    guards = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name in {"assert_mcp_tool_allowed", "require_read_only_tool"}
    ]
    assert len(guards) == 2
    for guard in guards:
        _assert_allowlist_only_guard(guard)
    assert orders_possible() is False


_PERMISSION_FLAGS = frozenset({"ORDERS_HARD_DISABLED", "REAL_ORDERS"})


def _assert_allowlist_only_guard(fn: ast.FunctionDef) -> None:
    """The guard accepts only an exact allowlist hit, then raises. No flag, no env."""
    names = [node.id for node in ast.walk(fn) if isinstance(node, ast.Name)]
    assert _PERMISSION_FLAGS.isdisjoint(names)
    assert "READ_ONLY_MCP_TOOLS" in names
    assert any(isinstance(node, ast.Raise) for node in ast.walk(fn))
    for node in ast.walk(fn):
        if isinstance(node, ast.Attribute) and node.attr in {"environ", "getenv"}:
            raise AssertionError(f"{fn.name} reads {node.attr}")
        if isinstance(node, ast.Constant) and node.value in _PERMISSION_FLAGS:
            raise AssertionError(f"{fn.name} names {node.value}")
    for stmt in fn.body:
        if isinstance(stmt, ast.Return):
            raise AssertionError(f"{fn.name} returns before the allowlist check")
        if isinstance(stmt, ast.If):
            test_names = [node.id for node in ast.walk(stmt.test) if isinstance(node, ast.Name)]
            assert "READ_ONLY_MCP_TOOLS" in test_names


def test_src_has_no_orders_permission_flag():
    """No source name or string can read the old flags to grant a write."""
    offenders: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC.parents[0]).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in _PERMISSION_FLAGS:
                offenders.append(f"{rel}:{node.lineno} name {node.id}")
            elif isinstance(node, ast.Constant) and node.value in _PERMISSION_FLAGS:
                offenders.append(f"{rel}:{node.lineno} literal {node.value!r}")
    assert offenders == []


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


def test_constructed_write_names_fail_the_guard():
    """Constant concat, f-strings, join, and % formatting are the same as a literal."""
    source = '''
place = "pla" + "ce_option_order"
also = f"{'can'}cel_option_order"
joined = "".join(["re", "place_option_order"])
formatted = "%s_option_order" % "submit"
exercise = "exer" + "cise_option"
chained = "pla" + "ce_" + "option_order"
'''
    offenders = _offenders_in_source(source, "src/agentic/services/added.py")
    for name in (
        "place_option_order",
        "cancel_option_order",
        "replace_option_order",
        "submit_option_order",
        "exercise_option",
    ):
        assert any(f"literal {name!r}" in item for item in offenders), name
    benign = 'label = "order" + " window"\n'
    assert _offenders_in_source(benign, "src/agentic/services/added.py") == []


def test_submit_and_exercise_prefixes_fail_the_guard():
    source = '''
def submit_open_order():
    return None

async def submit_close_order():
    return None

def exercise_option():
    return None

name = "exercise_option"
'''
    offenders = _offenders_in_source(source, "src/agentic/services/added.py")
    assert any("function submit_open_order" in item for item in offenders)
    assert any("function submit_close_order" in item for item in offenders)
    assert any("function exercise_option" in item for item in offenders)
    assert any("literal 'exercise_option'" in item for item in offenders)


def test_getattr_attached_after_the_class_fails_the_guard():
    source = '''
def fn(self, name):
    return None

class RobinhoodMCPBroker:
    pass

setattr(RobinhoodMCPBroker, "__getattr__", fn)
RobinhoodMCPBroker.__getattribute__ = fn

class QuoteAdapter:
    if True:
        def __getattr__(self, name):
            return None
    try:
        def __getattribute__(self, name):
            return None
    except Exception:
        pass

EvilBroker = type("EvilBroker", (), {"__getattr__": fn})
Helper = type("Helper", (), {"__getattr__": fn})
setattr(Helper, "__getattr__", fn)
'''
    offenders = _offenders_in_source(source, "src/agentic/services/added.py")
    assert any("hook RobinhoodMCPBroker.__getattr__" in item for item in offenders)
    assert any("hook RobinhoodMCPBroker.__getattribute__" in item for item in offenders)
    assert any("hook QuoteAdapter.__getattr__" in item for item in offenders)
    assert any("hook QuoteAdapter.__getattribute__" in item for item in offenders)
    assert any("hook EvilBroker.__getattr__" in item for item in offenders)
    assert not any("hook Helper." in item for item in offenders)


def test_run_scan_literal_is_only_forbidden_on_mcp_calls():
    """ThetaBot's later bot tool is also named run_scan. A bare literal must stay legal."""
    clean = '''
def run_scan():
    return "run_scan"

NAME = "add_to_watchlist"
OTHER = "create_alert"
THIRD = "create_scan"
'''
    assert _offenders_in_source(clean, "src/agentic/web/bot.py") == []
    dirty = '''
async def go(session, broker):
    await session.call_tool("run_scan", {})
    await broker._read("add_to_watchlist", {})
    await broker._call_tool("create_alert", {})
    require_read_only_tool("create_scan")
'''
    offenders = _offenders_in_source(dirty, "src/agentic/services/added.py")
    for name in ("run_scan", "add_to_watchlist", "create_alert", "create_scan"):
        assert any(f"call {name!r}" in item for item in offenders), name


def test_bare_write_prefix_is_not_a_tool():
    """``preview_`` with nothing after the underscore is not an order tool."""
    bare = 'label = "preview_"\nkeep = "place_"\nnote = "submit_"\n'
    assert _offenders_in_source(bare, "src/agentic/services/added.py") == []
    real = 'label = "preview_option"\n'
    offenders = _offenders_in_source(real, "src/agentic/services/added.py")
    assert any("preview_option" in item for item in offenders)


def test_keyword_name_format_and_fstring_shapes_fail_the_guard():
    source = '''
async def go(session):
    await session.call_tool(name="run_scan", arguments={})
    require_read_only_tool(name="create_scan")

built = "{}".format("place_option_order")
converted = f"{'cancel_option_order'!s}"
specified = f"{'review_option_order':s}"
joined = "{a}{b}".format(a="place_", b="option_order")
'''
    offenders = _offenders_in_source(source, "src/agentic/services/added.py")
    assert any("call 'run_scan'" in item for item in offenders)
    assert any("call 'create_scan'" in item for item in offenders)
    for name in ("place_option_order", "cancel_option_order", "review_option_order"):
        assert any(name in item for item in offenders), name
    assert sum("place_option_order" in item for item in offenders) >= 2


def test_annassign_setattr_match_and_broker_base_fail_the_guard():
    source = '''
def fn(self, name):
    return None

class RobinhoodMCPBroker:
    pass

RobinhoodMCPBroker.__getattr__: object = fn
object.__setattr__(RobinhoodMCPBroker, "__getattribute__", fn)

class QuoteAdapter:
    match 1:
        case 1:
            def __getattr__(self, name):
                return None

Spawn = type("Spawn", (RobinhoodMCPBroker,), {"__getattr__": fn})
Safe = type("Helper", (dict,), {"__getattr__": fn})
'''
    offenders = _offenders_in_source(source, "src/agentic/services/added.py")
    assert any("hook RobinhoodMCPBroker.__getattr__" in item for item in offenders)
    assert any("hook RobinhoodMCPBroker.__getattribute__" in item for item in offenders)
    assert any("hook QuoteAdapter.__getattr__" in item for item in offenders)
    assert any("hook Spawn.__getattr__" in item for item in offenders)
    assert not any("hook Helper." in item for item in offenders)
    assert not any("hook Safe." in item for item in offenders)


def test_dict_call_namespace_and_getattr_call_fail_the_guard():
    source = '''
def fn(self, name):
    return None

class Broker:
    pass

name = "Spawn"
Spawn = type(name, (Broker,), dict(__getattr__=fn))
Safe = type("Helper", (dict,), dict(__getattr__=fn))

async def go(session):
    await getattr(session, "call_tool")(name="run_scan")
    await getattr(session, "_read")("add_to_watchlist")
'''
    offenders = _offenders_in_source(source, "src/agentic/services/added.py")
    assert any("hook type.__getattr__" in item for item in offenders)
    assert not any("hook Helper." in item for item in offenders)
    assert any("call 'run_scan'" in item for item in offenders)
    assert any("call 'add_to_watchlist'" in item for item in offenders)

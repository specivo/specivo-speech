"""No log call writes an exception's text (or a tool's output): a check of the source.

An exception reaches a log line through ``core.error_text.safe_error`` (or as ``exc_info``,
whose formatters leave the messages out). The check follows the names a function binds to an
exception, and the names assigned from them, into the arguments of its log calls.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

SOURCE = Path(__file__).parent.parent / "src" / "specivo_speech"

_LEVELS = frozenset({"debug", "info", "warning", "error", "exception", "critical", "log"})
# Calls that say nothing of an exception's message, and attributes that are codes.
_SAFE_CALLS = frozenset({"safe_error", "type", "stack_without_messages", "unreachable_reason", "isinstance"})
_SAFE_ATTRIBUTES = frozenset({"code", "reason", "pool", "returncode"})
# Parameters named so hold an exception (they need no annotation to be followed).
_CONVENTIONAL = frozenset({"exc", "error", "err"})
_TOOL_OUTPUT = frozenset({"stderr", "stdout"})

# ``file: text of the argument``: why it may be written as it is.
ALLOWED = {
    "workers/media_steps.py: exc.detail": "MediaRefused.detail: our fixed words and numbers",
}


def _is_log_call(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _LEVELS):
        return False
    target = node.func.value
    if isinstance(target, ast.Call):  # logging.getLogger("x").error(...)
        target = target.func
    name = target.id if isinstance(target, ast.Name) else getattr(target, "attr", "")
    return name.lstrip("_") in {"log", "logger", "getLogger", "logging"}


def _raw(node: ast.AST, names: set[str]) -> bool:
    """Whether ``node`` shows the text of an exception among ``names``, or a tool's output."""
    if isinstance(node, ast.Call):
        called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if called in _SAFE_CALLS:
            return False
    if isinstance(node, ast.Attribute):
        if node.attr in _SAFE_ATTRIBUTES:
            return False
        if node.attr in _TOOL_OUTPUT:
            return True
    if isinstance(node, ast.Name):
        return node.id in names or node.id in _TOOL_OUTPUT
    return any(_raw(child, names) for child in ast.iter_child_nodes(node))


def _keeps_text(value: ast.AST, names: set[str]) -> bool:
    """Whether a value assigned from an exception is still its text: ``str(exc)`` and what is
    made of it, not what some other function works out from the exception (a delay, a code)."""
    if isinstance(value, ast.Call):
        if isinstance(value.func, ast.Attribute):
            if _keeps_text(value.func.value, names):  # str(exc).strip()
                return True
            return value.func.attr in {"join", "format"} and any(_keeps_text(a, names) for a in value.args)
        return getattr(value.func, "id", "") in {"str", "repr", "format"} and any(_raw(a, names) for a in value.args)
    if isinstance(value, ast.Name | ast.Attribute):
        return _raw(value, names)
    if isinstance(value, ast.IfExp):
        return _keeps_text(value.body, names) or _keeps_text(value.orelse, names)
    return any(_keeps_text(child, names) for child in ast.iter_child_nodes(value))


def _exception_names(function: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.arg):
            note = ast.unparse(node.annotation) if node.annotation else ""
            if node.arg in _CONVENTIONAL or "Exception" in note or "Error" in note:
                names.add(node.arg)
    while True:  # what is assigned from them, as far as it goes
        found = {
            target.id
            for node in ast.walk(function)
            if isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr)
            and node.value
            and _keeps_text(node.value, names)
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, ast.Name)
        }
        if found <= names:
            return names
        names |= found


def _offences(source: str) -> Iterator[tuple[int, str]]:
    tree = ast.parse(source)
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
    for scope in [*functions, tree]:
        names = _exception_names(scope) if scope is not tree else set()
        for call in ast.walk(scope):
            if not _is_log_call(call):
                continue
            assert isinstance(call, ast.Call)
            for argument in [*call.args, *(k.value for k in call.keywords if k.arg != "exc_info")]:
                if _raw(argument, names):
                    yield call.lineno, ast.unparse(argument)


def test_no_log_call_writes_an_exceptions_text() -> None:
    found = set()
    for file in sorted(SOURCE.rglob("*.py")):
        name = file.relative_to(SOURCE).as_posix()
        found |= {(name, line, text) for line, text in _offences(file.read_text(encoding="utf-8"))}
    raw = [f"{name}:{line}: {text}" for name, line, text in sorted(found) if f"{name}: {text}" not in ALLOWED]
    assert raw == [], "write safe_error(exc) (core.error_text) instead"
    assert {f"{name}: {text}" for name, _, text in found} >= ALLOWED.keys(), "an entry of ALLOWED is not needed"


@pytest.mark.parametrize(
    "line",
    [
        'log.warning("x: %s", exc)',
        'log.warning("x: %s", str(exc)[:200])',
        'log.warning(f"x: {exc}")',
        'log.warning("x: %s", exc.args)',
        'log.exception("x: %s", repr(exc))',
        'logging.getLogger("a").error("%s", exc)',
        'self.log.debug("x: %s", exc.result.stderr[-200:])',
        'why = str(exc).strip()\n        log.warning("x: %s", why)',
        'why = f"{type(exc)}: {exc}"\n        log.warning("x: %s", why)',
    ],
)
def test_the_check_finds_a_raw_message(line: str) -> None:
    assert list(_offences(f"def f(self):\n    try:\n        g()\n    except OSError as exc:\n        {line}\n"))


@pytest.mark.parametrize(
    "line",
    [
        'log.warning("x: %s", safe_error(exc))',
        'log.warning("x: %s", type(exc).__name__)',
        'log.warning("x: %s", exc.code)',
        'log.error("x", exc_info=exc)',
        'delay = wait_after(exc)\n        log.warning("x in %s", delay)',
        'log.exception("x")',
    ],
)
def test_the_check_passes_a_safe_line(line: str) -> None:
    assert not list(_offences(f"def f():\n    try:\n        g()\n    except OSError as exc:\n        {line}\n"))

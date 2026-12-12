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
_SAFE_ATTRIBUTES = frozenset({"code", "pool", "returncode"})
_OWN_ATTRIBUTE = "reason"  # a word on our own classes, the library's text on others (URLError)
# Parameters named so hold an exception (they need no annotation to be followed).
_CONVENTIONAL = frozenset({"exc", "error", "err"})
_TOOL_OUTPUT = frozenset({"stderr", "stdout"})
# Calls that give an exception's text or the exception itself (``task.exception()``).
_GIVES_TEXT = frozenset({"format_exc", "format_exception", "format_exception_only"})
_GIVES_EXCEPTION = frozenset({"exception"})
# What a command says to the operator at the terminal is not a log.
_TERMINAL = ("cli/", "doctor/")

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
    return name.lower().endswith(("log", "logger")) or name == "logging"


def _is_print(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and ast.unparse(node.func) in {"print", "warnings.warn", "warn"}


def _called(node: ast.Call) -> str:
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


OWN_CLASSES = frozenset(
    node.name
    for file in SOURCE.rglob("*.py")
    for node in ast.walk(ast.parse(file.read_text(encoding="utf-8")))
    if isinstance(node, ast.ClassDef)
)


class _Names(set[str]):
    """The names that hold an exception or its text; ``own``: those of our own classes only."""

    own: frozenset[str] = frozenset()


def _own(kind: ast.expr | None) -> bool:
    kinds = kind.elts if isinstance(kind, ast.Tuple) else [kind]
    return all(k is not None and ast.unparse(k).rsplit(".", 1)[-1] in OWN_CLASSES for k in kinds)


def _raw(node: ast.AST, names: _Names) -> bool:
    """Whether ``node`` shows the text of an exception among ``names``, or a tool's output."""
    if isinstance(node, ast.Call):
        if _called(node) in _SAFE_CALLS:
            return False
        if _called(node) in _GIVES_TEXT or (_called(node) in _GIVES_EXCEPTION and not _is_log_call(node)):
            return True
    if isinstance(node, ast.Attribute):
        if node.attr in _SAFE_ATTRIBUTES:
            return False
        if node.attr == _OWN_ATTRIBUTE and isinstance(node.value, ast.Name) and node.value.id in names.own:
            return False
        if node.attr in _TOOL_OUTPUT:
            return True
    if isinstance(node, ast.Name):
        return node.id in names or node.id in _TOOL_OUTPUT
    return any(_raw(child, names) for child in ast.iter_child_nodes(node))


def _keeps_text(value: ast.AST, names: _Names) -> bool:
    """Whether a value assigned from an exception is still its text: ``str(exc)`` and what is
    made of it, not what some other function works out from the exception (a delay, a code)."""
    if isinstance(value, ast.Call):
        if _called(value) in _GIVES_TEXT | _GIVES_EXCEPTION:
            return True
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


def _exception_names(function: ast.AST) -> _Names:
    names, foreign = _Names(), set()
    for node in ast.walk(function):
        if isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
            if not _own(node.type):
                foreign.add(node.name)
        elif isinstance(node, ast.arg):
            note = ast.unparse(node.annotation) if node.annotation else ""
            if node.arg in _CONVENTIONAL or "Exception" in note or "Error" in note:
                names.add(node.arg)
                if not _own(node.annotation):
                    foreign.add(node.arg)
    names.own = frozenset(names - foreign)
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


def _offences(source: str, terminal: bool = False) -> Iterator[tuple[int, str]]:
    tree = ast.parse(source)
    functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
    for scope in [*functions, tree]:
        names = _exception_names(scope) if scope is not tree else _Names()
        for call in ast.walk(scope):
            if not (_is_log_call(call) or (_is_print(call) and not terminal)):
                continue
            assert isinstance(call, ast.Call)
            for argument in [*call.args, *(k.value for k in call.keywords if k.arg not in {"exc_info", "file"})]:
                if _raw(argument, names):
                    yield call.lineno, ast.unparse(argument)


def test_no_log_call_writes_an_exceptions_text() -> None:
    found = set()
    for file in sorted(SOURCE.rglob("*.py")):
        name = file.relative_to(SOURCE).as_posix()
        found |= {
            (name, line, text) for line, text in _offences(file.read_text(encoding="utf-8"), name.startswith(_TERMINAL))
        }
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
        'AUDIT_LOG.warning("x: %s", exc)',
        'self._logger.warning("x: %s", exc)',
        'log.warning("x: %s", traceback.format_exc())',
        'why = format_exc()\n        log.warning("x: %s", why)',
        'log.warning("x: %s", sys.exception())',
        'log.warning("x: %s", task.exception())',
        'failed = task.exception()\n        log.warning("x: %s", failed)',
        'log.warning("x: %s", exc.reason)',
        "print(exc)",
        'warnings.warn(f"x: {exc}")',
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


def test_reason_is_a_word_on_our_own_classes_only() -> None:
    body = "def f():\n    try:\n        g()\n    except {} as exc:\n        log.warning('x: %s', exc.reason)\n"
    assert not list(_offences(body.format("ToolFailed")))
    assert list(_offences(body.format("(ToolFailed, URLError)")))


def test_a_command_may_print_an_error_at_the_terminal() -> None:
    line = "print(exc)"
    assert not list(
        _offences(f"def f():\n    try:\n        g()\n    except OSError as exc:\n        {line}\n", terminal=True)
    )

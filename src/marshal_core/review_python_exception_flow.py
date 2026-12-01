"""Compare exception-handler outcomes at equivalent Python try blocks."""

import ast
from collections import defaultdict
import json

from marshal_core.review_python_boundaries import _nodes

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SIMPLE_STATEMENTS = (ast.Pass, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Expr, ast.Delete)


def _handler_outcome(handler):
    if not handler.body:
        return None
    last = handler.body[-1]
    if not all(isinstance(stmt, _SIMPLE_STATEMENTS) for stmt in handler.body[:-1]):
        return None
    if isinstance(last, ast.Raise):
        return "raise", ast.unparse(last)[:220]
    if isinstance(last, ast.Return):
        return "return", ast.unparse(last)[:220]
    if isinstance(last, (ast.Break, ast.Continue)):
        return type(last).__name__.lower(), ast.unparse(last)
    if isinstance(last, _SIMPLE_STATEMENTS):
        return "fallthrough", ""
    return None


def _functions(statements, parent=""):
    for node in statements:
        if isinstance(node, _FUNCTIONS):
            yield parent + node.name, node
        elif isinstance(node, ast.ClassDef):
            yield from _functions(node.body, parent + node.name + ".")


def _handlers(tree):
    handlers = defaultdict(list)
    for name, function in _functions(tree.body):
        for site in _nodes(function.body):
            if not isinstance(site, ast.Try):
                continue
            protected = tuple(ast.dump(stmt) for stmt in site.body)
            for handler in site.handlers:
                caught = ast.unparse(handler.type) if handler.type is not None else "bare except"
                handlers[name, protected, caught].append((site, handler))
    return handlers


def _calls(statements):
    calls = dict.fromkeys(ast.unparse(node)[:180] for node in _nodes(statements)
                          if isinstance(node, ast.Call))
    return list(calls)[:6]


def python_exception_flow_observations(locations, read):
    """Find changes in terminal action while the protected code and caught type stay identical."""
    result = []
    for path, index in locations.items():
        if not path.endswith(".py"):
            continue
        try:
            base, head = (_handlers(ast.parse("".join(read(side, path)))) for side in ("base", "head"))
        except (SyntaxError, ValueError, RecursionError):
            continue
        changed = {line for line, role in index.items() if role == "changed_line"}
        for signature, candidates in head.items():
            originals = base.get(signature, [])
            if len(candidates) != 1 or len(originals) != 1:
                continue
            site, handler = candidates[0]
            before_handler = originals[0][1]
            if not any(handler.lineno <= line <= handler.end_lineno for line in changed):
                continue
            before = _handler_outcome(before_handler)
            after = _handler_outcome(handler)
            if before is None or after is None or before[0] == after[0]:
                continue
            name, _, caught = signature
            result.append({"file": path, "function": name, "caught": caught,
                           "base_line": before_handler.lineno, "head_line": handler.lineno,
                           "base_outcome": before[0], "head_outcome": after[0],
                           "base_terminal": before[1], "head_terminal": after[1],
                           "protected_calls": _calls(site.body)})
            if len(result) == 6:
                return result
    return result


def python_exception_flow_guidance(rows):
    return (
        "Pinned Python exception-handler control-flow changes. The protected statements and caught "
        "exception type are unchanged across revisions. This compares the handler's explicit exit "
        "on normal execution, without proving which operations can raise or how outer callers "
        "handle the result. Trace the actual callers and a valid input before claiming a regression.\n"
        + json.dumps(rows, separators=(",", ":"), ensure_ascii=False)
    )
